"""A historical binding is a claim, not permission to publish or replace a file."""

from __future__ import annotations

import asyncio
import time
from collections import ChainMap
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from src.core.config import ConfigManager
from src.core.error_text import describe_exception
from src.services.binding_index import BindingIndex
from src.services.docx_service import DocxService
from src.services.drive_service import DriveFile, DriveNode, DriveService
from src.services.file_workspace import FileWorkspace, IdentityChanged, WorkspaceError
from src.services.legacy_documents import LegacyDocuments
from src.services.projection_guard import PartialProjection
from src.services.sync_link_service import (
    SyncLinkItem,
    SyncLinkService,
    stream_task_links,
)
from src.services.sync_runner_state import SyncFileEvent, SyncTaskStatus
from src.services.sync_task_service import SyncTaskItem
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import fingerprint

REVIEW_BATCH_SIZE = 16
REVIEW_BATCH_SECONDS = 45.0
REVIEW_RETRY_SECONDS = 24 * 3600
ERROR_RETRY_SECONDS = 300


def review_due(link: SyncLinkItem, modified: float | None = None, *, changed: bool = False) -> bool:
    # Hints can only postpone a *read*. They never clear review_pending or authorize a transfer.
    stamp = link.review_checked_at
    if changed or not stamp or not link.review_result:
        return True
    if modified and link.review_seen_mtime and link.review_seen_mtime != modified:
        return True
    delay = ERROR_RETRY_SECONDS if link.review_result == "failed" else REVIEW_RETRY_SECONDS
    return not 0 <= time.time() - stamp < delay


def review_order(link: SyncLinkItem) -> tuple[float, str]:
    # A permanently inaccessible file cannot starve the unexamined tail after a restart.
    return link.review_checked_at or 0, link.local_path


@dataclass
class ReviewRun:
    attempted: set[Path] = field(default_factory=set)
    checked: set[Path] = field(default_factory=set)
    references: dict[str, Path] | None = None
    scheduled: bool = False
    folders: dict[str, list[DriveFile]] = field(default_factory=dict)
    observed: dict[Path, float] = field(default_factory=dict)
    spent: int = 0
    started: float | None = None
    blocked_tokens: set[str] = field(default_factory=set)
    ancestors: set[Path] = field(default_factory=set)
    ambiguous_folders: set[Path] = field(default_factory=set)


_current: ContextVar[ReviewRun | None] = ContextVar("review_run", default=None)


@contextmanager
def review_run(*, scheduled: bool = False) -> Iterator[ReviewRun]:
    """A verify-only pass must not fall through to a second transfer in the same job."""
    run = ReviewRun(scheduled=scheduled)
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


def reserve_ambiguous_folders(root: Path, folders: list[tuple[DriveNode, Path]]) -> list[Path]:
    """Drive traversal visits each folder token once. Never elect the first of two direct entries."""
    run = _current.get()
    direct: dict[str, list[Path]] = {}
    counts: dict[Path, int] = {}
    for node, relative in folders:
        if not node.via_shortcut and not node.shortcut_info:
            path = root / relative
            direct.setdefault(node.token, []).append(path)
            counts[path] = counts.get(path, 0) + 1
    ambiguous = {
        path for paths in direct.values() for path in paths if len(paths) > 1 or counts[path] > 1
    }
    if run is not None:
        ambiguous -= run.ambiguous_folders
        run.ambiguous_folders.update(ambiguous)
        for path in ambiguous:
            reserve_for_review(path)
    return sorted(ambiguous)


def already_reviewed(path: Path, token: str | None = None, *, recursive: bool = False) -> bool:
    run = _current.get()
    return run is not None and (
        path in run.attempted
        or token in run.blocked_tokens
        or (recursive and path in run.ancestors)
        or (bool(run.ambiguous_folders) and any(p in run.ambiguous_folders for p in path.parents))
    )


def has_review_decision(path: Path) -> bool:
    run = _current.get()
    return run is not None and path in run.checked


def delete_protected(link: SyncLinkItem) -> bool:
    return link.review_pending or link.publication_pending or already_reviewed(
        Path(link.local_path),
        link.cloud_token,
        recursive=link.cloud_type == "folder",
    )


def count_review(status: SyncTaskStatus, event: SyncFileEvent) -> None:
    if event.status == "reviewed":
        status.skipped_files += 1
    elif event.status == "failed":
        status.failed_files += 1
        status.last_error = event.message


def _seconds(stamp: str | None) -> float | None:
    if not stamp or len(stamp) > 19 or not stamp.isdecimal():
        return None
    mtime = float(stamp)
    while mtime >= 1e11:
        mtime /= 1000
    return mtime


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
    changed: bool = False,
) -> SyncFileEvent:
    path = Path(link.local_path)
    reserve_for_review(path)
    run = _current.get() or ReviewRun()
    run.checked.add(path)
    observed = _seconds(expected_member[1]) if expected_member else None
    if run.scheduled:
        if (
            not review_due(link, observed, changed=changed)
            or run.spent >= REVIEW_BATCH_SIZE
            or (run.started is not None and time.monotonic() - run.started >= REVIEW_BATCH_SECONDS)
        ):
            return SyncFileEvent(path=str(path), status="review_deferred")
        if run.started is None:
            run.started = time.monotonic()
        run.spent += 1
    try:
        event = await _inspect_binding(
            task,
            link,
            links,
            drive,
            docs,
            projector,
            run=run,
            references=references,
            expected_member=expected_member,
        )
    except Exception as exc:
        event = SyncFileEvent(
            path=str(path), status="failed", message="历史核对读取失败 · " + describe_exception(exc)
        )
    if event.status != "reviewed" and hasattr(links, "record_review_attempt"):
        await links.record_review_attempt(link, event.status, run.observed.get(path, observed))
    return event


async def _inspect_binding(
    task: SyncTaskItem,
    link: SyncLinkItem,
    links: SyncLinkService,
    drive: DriveService,
    docs: DocxService,
    projector: DocxTranscoder | None,
    *,
    run: ReviewRun,
    references: dict[str, Path] | None = None,
    expected_member: tuple[str, str | None] | None = None,
) -> SyncFileEvent:
    """Read either way, with no API for installing a download or writing to Drive."""
    path = Path(link.local_path)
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
        parent, member = await ws.member(drive, bound, initial_cache=run.folders)
        if expected_member is not None and (member.name, member.modified_time) != expected_member:
            raise IdentityChanged("云端清单已变化，保留双方，下次重新核对")
        mtime = _seconds(member.modified_time)
        if not mtime:
            raise WorkspaceError("飞书未提供有效的更新时间")

        run.observed[path] = mtime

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

        own = {link.cloud_token: path}

        async def related():
            if references is not None:
                return ChainMap(own, references)
            if run.references is None:
                run.references = BindingIndex(
                    [item async for item in stream_task_links(links, task.id)]
                ).unambiguous()
            return ChainMap(own, run.references)

        owned = projector is None
        converter = projector or DocxTranscoder()
        try:
            report = await LegacyDocuments(ws, docs, converter).inspect(
                bound,
                own,
                load_references=related,
                action="verify",
                drive=drive,
                mtime=mtime,
                cloud_name=member.name,
                cloud_parent=parent,
                check_member=validate,
            )
        finally:
            if owned:
                await converter.close()
    except (PartialProjection, IdentityChanged) as exc:
        # A projection guard may fire before attachments are readable. Only
        # a full comparison below is evidence that a prior read fault recovered.
        return SyncFileEvent(path=str(path), status="identity_review", message=str(exc))
    if report.verified:
        return SyncFileEvent(
            path=str(path),
            status="reviewed",
            message=(
                "正文仅存在编码标记或换行差异，已核对资源和修订号，保留本地原始字节"
                if report.transport_only
                else "旧映射内容和资源一致，已核对修订号，未改写文件"
            ),
        )
    return SyncFileEvent(
        path=str(path),
        status="review_required",
        message="旧映射存在差异，已保留双方，可在「文件与版本」中核对",
    )
