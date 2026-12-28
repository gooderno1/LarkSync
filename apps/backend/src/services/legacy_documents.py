"""Verify pre-upgrade online-document mappings without treating a timestamp as consent."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from src.services.docx_revision import read_revision, stamp_revision
from src.services.docx_service import DocxService
from src.services.file_versions import Comparison, compare_files
from src.services.file_workspace import (
    BoundFile,
    FileWorkspace,
    IdentityChanged,
    WorkspaceError,
    checked_path,
)
from src.services.file_writer import FileWriter
from src.services.markdown_identity import direction_allowed
from src.services.sync_path_mode import allows_resource_download, resource_scope
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import (
    fingerprint,
    install_download,
    keep_version,
    signature,
    stage_download,
)

Decision = Literal["copy", "local", "cloud", "verify"]


class Review(Comparison):
    proof: str
    can_upload: bool
    can_download: bool
    resources_match: bool
    resources: int
    saved_path: str | None = None
    verified: bool = False


def resource_manifest(base: Path, main: Path) -> dict[str, str]:
    return {
        p.relative_to(base).as_posix(): signature(p)[0] for p in base.rglob("*") if p.is_file() and p != main
    }


def local_resources(path: Path, resources: dict[str, str]) -> dict[str, str | None]:
    return {rel: fingerprint(checked_path(path.parent, rel)) for rel in resources}


def copy_verified(source: Path, target: Path, digest: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())
    if fingerprint(target) != digest:
        raise WorkspaceError("保存的对照稿校验不一致，已停止")


def archive_projection(
    workspace: FileWorkspace, bound: BoundFile, main: Path, resources: dict[str, str], digest: str
) -> Path:
    target = workspace.recovery_folder(bound) / main.name
    for rel, expected in resources.items():
        copy_verified(main.parent / rel, checked_path(target.parent, rel), expected)
    copy_verified(main, target, digest)
    return target


def install_projection(
    task_id: str,
    path: Path,
    main: Path,
    resources: dict[str, str],
    before: str | None,
    digest: str,
    mtime: float,
):
    # Never replace a user's unrelated same-name resource.
    for rel, expected in resources.items():
        dest = checked_path(path.parent, rel)
        actual = fingerprint(dest)
        if actual is not None and actual != expected:
            raise WorkspaceError("本机已有不同内容的同名附件，请先另存对照稿核对")
    for rel, expected in resources.items():
        dest = checked_path(path.parent, rel)
        if not dest.exists():
            copy_verified(main.parent / rel, dest, expected)
    if local_resources(path, resources) != resources:
        raise WorkspaceError("本地附件在核对期间改变")
    with stage_download(path) as staged:
        copy_verified(main, staged, digest)
        os.utime(staged, (mtime, mtime))
        return install_download(task_id, path, staged, before, baseline=before)


class LegacyDocuments:
    def __init__(self, workspace: FileWorkspace, docs: DocxService, transcoder: DocxTranscoder):
        self.ws = workspace
        self.docs = docs
        self.transcoder = transcoder

    async def inspect(
        self,
        bound: BoundFile,
        link_map: dict[str, Path],
        *,
        action: Decision | None = None,
        proof: str | None = None,
        mtime: float = 0,
        cloud_name: str | None = None,
        cloud_parent: str | None = None,
        check_member: Callable[[], Awaitable[None]] | None = None,
    ) -> Review:
        link = bound.link
        if not link.review_pending or link.cloud_type not in {"doc", "docx"}:
            raise WorkspaceError("该映射已处理或类型不符，请刷新列表")
        token = link.cloud_token
        revision = await read_revision(self.docs, token)
        if not revision:
            raise WorkspaceError("无法核对在线文档修订号，保留旧映射")
        with tempfile.TemporaryDirectory(prefix="larksync-check-") as name:
            sandbox = Path(name) / "projection"
            projected = sandbox / bound.relative
            projected.parent.mkdir(parents=True, exist_ok=True)
            mapped = {
                k: sandbox / v.relative_to(self.ws.root)
                for k, v in link_map.items()
                if v.is_relative_to(self.ws.root)
            }
            blocks = await self.docs.list_blocks(token)
            # Preview, verification and archival are scratch reads. Installing a
            # projection still has to pass independent checks for every destination.
            with self.ws.project_resources(projected.parent, bound.path.parent, inspect_only=True):
                text = await self.transcoder.to_markdown(
                    token, blocks, base_dir=projected.parent, link_map=mapped
                )
            async def external_files(subdir: str) -> dict[str, tuple[str, str]]:
                from src.services.docx_parser import BLOCK_TYPE_FILE

                if not any(block.get("block_type") == BLOCK_TYPE_FILE for block in blocks):
                    return {}
                scratch = Path(name) / subdir
                with self.ws.project_resources(scratch, self.ws.root, inspect_only=True):
                    return await self.transcoder.check_mapped_attachments(
                        blocks, link_map, self.ws.root, scratch,
                    )

            def external_hashes(items: dict[str, tuple[str, str]]) -> dict[str, str | None]:
                return {rel: fingerprint(checked_path(self.ws.root, rel)) for rel in items}

            external = await external_files("linked")
            observed = await asyncio.to_thread(external_hashes, external)
            external_match = all(observed[rel] == digest for rel, (_, digest) in external.items())
            if not text.strip():
                raise WorkspaceError("在线文档转换为空，已保留当前文件和映射")
            FileWriter.write_markdown(projected, text, mtime or 1)
            before = await self.ws.resolve(bound.relative, bound.binding)
            if not before.link.review_pending:
                raise IdentityChanged("这份旧映射已经核对，请刷新列表")
            comparison = await asyncio.to_thread(compare_files, bound.path, projected)
            resources = await asyncio.to_thread(resource_manifest, projected.parent, projected)
            current = await asyncio.to_thread(local_resources, bound.path, resources)
            evidence = json.dumps(
                [
                    bound.binding,
                    revision,
                    comparison.current_hash,
                    comparison.selected_hash,
                    resources,
                    current,
                    external,
                    observed,
                ],
                sort_keys=True,
            )
            stamp = hashlib.sha256(evidence.encode()).hexdigest()
            report = Review(
                **comparison.model_dump(),
                proof=stamp,
                resources_match=resources == current and external_match,
                resources=len(resources) + len(external),
                can_upload=bool(comparison.current_size and direction_allowed(self.ws.task, link, "upload")),
                can_download=external_match and direction_allowed(self.ws.task, link, "download")
                and all(allows_resource_download(bound.path.parent / rel, self.ws.task) for rel in resources),
            )
            if revision != await read_revision(self.docs, token):
                raise IdentityChanged("核对期间云文档已变化，请重新预览")
            if action is None:
                return report
            if action != "verify" and proof != stamp:
                raise WorkspaceError("两端内容或资源在预览后发生变化，请重新核对")
            if (action == "local" and not report.can_upload) or (
                action == "cloud" and not report.can_download
            ):
                raise WorkspaceError("当前同步方向或文件状态不允许该操作")
            if action != "copy" and (not mtime or mtime <= 0):
                raise WorkspaceError("缺少可信的云端修改时间，不能确认旧映射")
            self.ws.protected_storage(bound)
            if action != "verify":
                saved = await asyncio.to_thread(
                    archive_projection, self.ws, bound, projected, resources, report.selected_hash
                )
                report.saved_path = str(saved)
            if action == "copy":
                return report
            if report.current_hash is not None:
                await asyncio.to_thread(
                    keep_version, self.ws.task.id, bound.path, bound.path, report.current_hash
                )
            if action == "verify" and (
                report.current_hash != report.selected_hash or not report.resources_match
            ):
                return report
            if external and await external_files("linked-confirm") != external:
                raise IdentityChanged("核对期间关联附件已更新，保留双方")
            if check_member is not None:
                await check_member()
            latest = await self.ws.resolve(bound.relative, bound.binding)
            if (
                not latest.link.review_pending
                or revision != await read_revision(self.docs, token)
                or await asyncio.to_thread(fingerprint, bound.path) != report.current_hash
                or await asyncio.to_thread(local_resources, bound.path, resources) != current
                or await asyncio.to_thread(external_hashes, external) != observed
            ):
                raise IdentityChanged("提交前内容或映射已变化，保留现状")
            if action == "cloud":
                _, size, modified = await asyncio.to_thread(
                    install_projection,
                    self.ws.task.id,
                    bound.path,
                    projected,
                    resources,
                    report.current_hash,
                    report.selected_hash,
                    mtime,
                )
            elif action == "local":
                # Confirm the *cloud* baseline only. The local file stays dirty until a verified upload.
                size, modified = report.selected_size, 0.0
            else:
                digest, size, modified = await asyncio.to_thread(signature, bound.path)
                if digest != report.selected_hash:
                    raise IdentityChanged("本地已变化，未确认旧映射")
            from src.services.sync_runner import SyncTaskRunner

            confirmed_revision = stamp_revision(link.cloud_revision, revision)
            with resource_scope(self.ws.task):
                resource_signature = (
                    None
                    if action == "local"
                    else await asyncio.to_thread(
                        SyncTaskRunner._calculate_local_resource_signature, text, bound.path.parent
                    )
                )
            # Hash calculation itself may overlap a user save. Never baseline
            # the changed resource under the previous projection's revision.
            if action == "verify" and (
                await asyncio.to_thread(local_resources, bound.path, resources) != current
                or await asyncio.to_thread(external_hashes, external) != observed
                or await asyncio.to_thread(fingerprint, bound.path) != report.current_hash
                or revision != await read_revision(self.docs, token)
            ):
                raise IdentityChanged("生成基线时正文、附件或修订号已变化，保留原映射")
            await self.ws.links.upsert_link(
                local_path=str(bound.path),
                task_id=self.ws.task.id,
                cloud_token=token,
                cloud_type=link.cloud_type,
                cloud_parent_token=cloud_parent or link.cloud_parent_token,
                cloud_name=cloud_name,
                cloud_mtime=mtime,
                local_hash=report.selected_hash,
                local_size=size,
                local_mtime=modified,
                cloud_revision=confirmed_revision,
                review_pending=False,
                expected_pending=bound.link,
                local_resource_signature=resource_signature,
                resource_sync_revision="" if action == "local" else confirmed_revision,
            )
            report.verified = True
            return report
