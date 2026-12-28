"""A historical binding is a claim, not permission to publish or replace a file."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from src.core.config import ConfigManager
from src.services.binding_index import BindingIndex
from src.services.docx_service import DocxService
from src.services.drive_service import DriveService
from src.services.file_workspace import FileWorkspace, IdentityChanged, WorkspaceError
from src.services.legacy_documents import LegacyDocuments
from src.services.sync_link_service import (
    SyncLinkItem,
    SyncLinkService,
    stream_task_links,
)
from src.services.sync_runner_state import SyncFileEvent
from src.services.sync_task_service import SyncTaskItem
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import fingerprint


@dataclass
class ReviewRun:
    attempted: set[Path] = field(default_factory=set)
    references: dict[str, Path] | None = None
    blocked_tokens: set[str] = field(default_factory=set)
    ancestors: set[Path] = field(default_factory=set)


_current: ContextVar[ReviewRun | None] = ContextVar("review_run", default=None)


@contextmanager
def review_run() -> Iterator[ReviewRun]:
    """A verify-only pass must not fall through to a second transfer in the same job."""
    run = ReviewRun()
    reset = _current.set(run)
    try:
        yield run
    finally:
        _current.reset(reset)


def reserve_for_review(path: Path, token: str | None = None) -> None:
    """Freeze a path across reconciliation, both directions and delayed deletes."""
    run = _current.get()
    if run is None:
        return
    run.attempted.add(path)
    run.ancestors.update(path.parents)
    if token:
        run.blocked_tokens.add(token)


def already_reviewed(path: Path, token: str | None = None, *, recursive: bool = False) -> bool:
    run = _current.get()
    return run is not None and (
        path in run.attempted or token in run.blocked_tokens or (recursive and path in run.ancestors)
    )


def delete_protected(link: SyncLinkItem) -> bool:
    return link.review_pending or already_reviewed(
        Path(link.local_path),
        link.cloud_token,
        recursive=link.cloud_type == "folder",
    )


async def review_binding(
    task: SyncTaskItem,
    link: SyncLinkItem,
    links: SyncLinkService,
    drive: DriveService,
    docs: DocxService,
    projector: DocxTranscoder | None,
    *,
    references: dict[str, Path] | None = None,
    expected_member: tuple[str, str | None] | None = None,
) -> SyncFileEvent:
    """Read either way, with no API for installing a download or writing to Drive."""
    path = Path(link.local_path)
    run = _current.get() or ReviewRun()
    reserve_for_review(path)
    ws = FileWorkspace(
        task,
        links,
        ignore_hidden=ConfigManager.get().config.ignore_hidden_cache_paths,
    )
    try:
        row = ws.row(link)
        if not row or link.protected_binding or link.via_shortcut:
            raise IdentityChanged("原始路径或快捷方式受保护，未更新映射")
        bound = await ws.resolve(row.path, row.binding)
        initial = await asyncio.to_thread(fingerprint, bound.path)
        if initial is None:
            raise IdentityChanged("本地文件缺失，保留旧映射，未联动删除")
        parent, member = await ws.member(drive, bound)
        if expected_member is not None and (member.name, member.modified_time) != expected_member:
            raise IdentityChanged("云端清单已变化，保留双方，下次重新核对")
        if not member.modified_time or not member.modified_time.isdecimal():
            raise WorkspaceError("飞书未提供有效的更新时间")
        mtime = float(member.modified_time)
        while mtime >= 1e11:
            mtime /= 1000

        async def validate() -> None:
            fresh_parent, fresh = await ws.member(drive, bound)
            if (fresh_parent, fresh.name, fresh.modified_time) != (
                parent,
                member.name,
                member.modified_time,
            ):
                raise IdentityChanged("核对时云端位置或版本已变化，保留双方")
            if await asyncio.to_thread(fingerprint, bound.path) != initial:
                raise IdentityChanged("核对时本地文件已变化，保留双方")

        if references is None:
            if run.references is None:
                run.references = BindingIndex(
                    [item async for item in stream_task_links(links, task.id)]
                ).unambiguous()
            references = run.references
        owned = projector is None
        converter = projector or DocxTranscoder()
        try:
            report = await LegacyDocuments(ws, docs, converter).inspect(
                bound,
                {**references, link.cloud_token: path},
                action="verify",
                mtime=mtime,
                cloud_name=member.name,
                cloud_parent=parent,
                check_member=validate,
            )
        finally:
            if owned:
                await converter.close()
    except IdentityChanged as exc:
        return SyncFileEvent(path=str(path), status="identity_review", message=str(exc))
    if report.verified:
        return SyncFileEvent(
            path=str(path),
            status="reviewed",
            message="旧映射内容和资源一致，已核对修订号，未改写文件",
        )
    return SyncFileEvent(
        path=str(path),
        status="review_required",
        message="旧映射存在差异，已保留双方，可在「文件与版本」中核对",
    )
