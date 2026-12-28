"""Task-scoped, opaque file selections shared by history and collaboration."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from src.core.account_context import current_account_id
from src.core.sync_path_policy import should_ignore_sync_path
from src.db.models import LEGACY_ACCOUNT_ID
from src.services.drive_service import DriveFile, DriveService
from src.services.sync_link_service import (
    SyncLinkItem,
    SyncLinkService,
    stream_task_links,
)
from src.services.sync_path_mode import PathSyncRule
from src.services.sync_task_service import SyncTaskItem
from src.services.transfer_guard import history_dir


class WorkspaceError(RuntimeError):
    """Safe for the local UI. Never include tokens, response bodies or URLs."""


class IdentityChanged(WorkspaceError):
    """Evidence is insufficient to change this mapping. Not a transfer failure."""


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=4096)
    binding: str = Field(pattern=r"^[0-9a-f]{64}$")


class FileRow(Selection):
    kind: str
    review_pending: bool = False
    review_result: str | None = None
    via_shortcut: bool = False
    pair_role: str | None = None


@dataclass(frozen=True)
class BoundFile:
    path: Path
    relative: str
    binding: str
    link: SyncLinkItem


def checked_path(root: Path, relative: str) -> Path:
    try:
        normalized = PathSyncRule(path=relative, kind="file", sync_mode="bidirectional").path
    except ValueError as exc:
        raise WorkspaceError("请使用任务内的相对路径") from exc
    if normalized != relative or not root.is_absolute():
        raise WorkspaceError("文件路径不规范")
    path = root
    for part in ["", *normalized.split("/")]:
        path = path / part
        if (
            part
            and os.name == "nt"
            and (
                part.endswith((" ", "."))
                or (os.path.isreserved(part) if hasattr(os.path, "isreserved") else Path(part).is_reserved())
            )
        ):
            raise WorkspaceError("不支持特殊文件路径")
        try:
            attrs = path.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISLNK(attrs.st_mode)
            or getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise WorkspaceError("不支持链接或重解析目录")
    if not path.resolve().is_relative_to(root.resolve()) or (path.exists() and not path.is_file()):
        raise WorkspaceError("文件不在任务目录内")
    return path


async def cloud_children(drive: DriveService, folder: str) -> list[DriveFile]:
    seen: set[str] = set()
    token = None
    result = []
    while True:
        page = await drive.list_files(folder, page_token=token)
        result.extend(page.files)
        if not page.has_more:
            return result
        token = page.next_page_token
        if not token or token in seen:
            raise WorkspaceError("云端清单不完整，已停止操作")
        seen.add(token)


class FileWorkspace:
    def __init__(
        self,
        task: SyncTaskItem,
        links: SyncLinkService,
        *,
        ignore_hidden: bool = True,
        roots: tuple[Path, ...] = (),
    ):
        self.task = task
        self.links = links
        self.root = Path(task.local_path)
        self.ignore_hidden = ignore_hidden
        self.roots = (*roots, self.root)
        if task.account_id != (current_account_id() or LEGACY_ACCOUNT_ID):
            raise WorkspaceError("请重新选择当前账号的任务")

    def _visible(self, link: SyncLinkItem) -> str | None:
        if (
            link.account_id != self.task.account_id
            or link.task_id != self.task.id
            or link.cloud_type == "folder"
            or ".." in Path(link.local_path).parts
            or not link.cloud_token
        ):
            return None
        path = Path(link.local_path)
        from src.services.markdown_identity import natural_path

        if any(
            should_ignore_sync_path(
                task_root=self.root,
                path=target,
                ignored_subpaths=self.task.ignored_subpaths,
                ignore_hidden_cache_paths=self.ignore_hidden,
            )
            for target in {path, natural_path(path, link.cloud_type, link.cloud_name)}
        ):
            return None
        return path.relative_to(self.root).as_posix()

    def row(self, link: SyncLinkItem) -> FileRow | None:
        if link.cloud_type not in {"file", "doc", "docx"}:
            return None
        relative = self._visible(link)
        if not relative:
            return None
        identity = "\0".join(
            [
                self.task.account_id,
                self.task.id,
                str(self.root),
                self.task.cloud_folder_token,
                relative,
                link.cloud_type,
                link.cloud_token,
                link.cloud_parent_token or "",
                link.cloud_name or "",
                str(link.review_pending),
                str(link.via_shortcut),
                link.pair_role or "",
                link.pair_path or "",
                link.origin_hash or "",
            ]
        )
        return FileRow(
            path=relative,
            binding=hashlib.sha256(identity.encode()).hexdigest(),
            kind=link.cloud_type,
            review_pending=link.review_pending,
            review_result=link.review_result if link.review_pending else None,
            via_shortcut=link.via_shortcut,
            pair_role=link.pair_role,
        )

    def _review_lists(self, pending: list[SyncLinkItem], shared: list[SyncLinkItem]):
        rows = [row for link in pending if (row := self.row(link))]
        groups: dict[tuple[str, str], list[str]] = {}
        for link in shared:
            if relative := self._visible(link):
                groups.setdefault((link.cloud_token, link.cloud_type), []).append(relative)
        visible_groups = [
            {"kind": kind, "paths": paths}
            for (_, kind), paths in groups.items() if len(paths) > 1
        ]
        counts = dict(waiting=0, review_required=0, identity_review=0, failed=0)
        for row in rows:
            counts[row.review_result if row.review_result in counts else "waiting"] += 1
        return rows, visible_groups, {**counts, "shared": len(visible_groups)}

    async def search(
        self, query: str, offset: int, limit: int, *, pending: bool = False, review: str = "",
    ) -> dict:
        if hasattr(self.links, "shared_bindings"):
            claims = await self.links.pending_reviews(self.task.id)
            duplicates = await self.links.shared_bindings(self.task.id)
        else:
            duplicates = [item async for item in stream_task_links(self.links, self.task.id)]
            claims = [item for item in duplicates if item.review_pending]
        waiting, shared, counts = await asyncio.to_thread(self._review_lists, claims, duplicates)
        query = query.casefold()
        if review == "shared":
            # A group has no selection/binding and cannot be passed to a write API.
            matched = [g for g in shared if any(query in path.casefold() for path in g["paths"])]
            return {
                "reviews": counts, "items": [], "groups": matched[offset:offset+limit],
                "has_more": len(matched) > offset + limit,
            }
        if pending or review:
            matches = [
                row for row in waiting if query in row.path.casefold()
                and (not review or review == (row.review_result or "waiting"))
            ]
            return {"reviews": counts, "items": matches[offset:offset+limit], "has_more": len(matches)>offset+limit}
        rows = []
        index = 0
        async for link in stream_task_links(self.links, self.task.id):
            if query not in link.local_path.casefold():
                continue
            row = self.row(link)
            if not row or query not in row.path.casefold():
                continue
            if index >= offset:
                if len(rows) == limit:
                    return {"reviews": counts, "items": rows, "has_more": True}
                rows.append(row)
            index += 1
        return {"reviews": counts, "items": rows, "has_more": False}

    async def resolve(self, relative: str, binding: str) -> BoundFile:
        path = checked_path(self.root, relative)
        link = await self.links.get_by_local_path(str(path))
        row = self.row(link) if link else None
        if not link or not row or row.binding != binding or row.path != relative:
            raise IdentityChanged("文件映射已变化，请刷新列表后重新选择")
        return BoundFile(path, relative, binding, link)

    async def confirm_member(self, drive: DriveService, bound: BoundFile) -> str:
        parent, _ = await self.member(drive, bound)
        return parent

    async def member(
        self, drive: DriveService, bound: BoundFile, *, initial_cache: dict[str, list[DriveFile]] | None = None,
    ) -> tuple[str, DriveFile]:
        """Rewalk from the allowed root. A stale link alone cannot authorize writes."""
        from src.services.path_sanitizer import sanitize_filename

        if bound.link.via_shortcut:
            raise IdentityChanged("快捷方式只允许读取，不能更新或删除其指向的对象")
        async def children(token: str) -> list[DriveFile]:
            # Only a review's preliminary read may reuse a page. Every commit
            # rewalks the complete hierarchy without this cache.
            if initial_cache is not None and token in initial_cache:
                return initial_cache[token]
            entries = await cloud_children(drive, token)
            if initial_cache is not None and len(initial_cache) < 32:
                initial_cache[token] = entries
            return entries

        ancestors: dict[str, Path] = {}

        async def walk(parts: tuple[str, ...], *, primary: bool = False) -> str | None:
            parent = self.task.cloud_folder_token
            seen = {parent}
            for index, name in enumerate(parts):
                entries = await children(parent)
                matches = [
                    item.token for item in entries
                    if item.type == "folder" and not item.shortcut_info
                    and (not item.parent_token or item.parent_token == parent)
                    and sanitize_filename(item.name) == name
                ]
                if not matches:
                    return None
                if len(matches) != 1 or matches[0] in seen or sum(
                    item.token == matches[0] and not item.shortcut_info for item in entries
                ) != 1:
                    raise IdentityChanged("无法唯一确认云端所在目录，请重新同步")
                parent = matches[0]
                seen.add(parent)
                if primary:
                    ancestors[parent] = self.root.joinpath(*parts[:index+1])
            return parent

        parent = await walk(Path(bound.relative).parts[:-1], primary=True)
        if not parent:
            raise IdentityChanged("无法唯一确认云端所在目录，请重新同步")
        if bound.link.cloud_parent_token and parent != bound.link.cloud_parent_token:
            raise IdentityChanged("映射的云端父目录已改变，请重新同步")
        from src.services.markdown_identity import natural_path

        members = await children(parent)
        direct = [item for item in members if item.token == bound.link.cloud_token]
        if len(direct) != 1:
            raise IdentityChanged("对象在完整目录中缺失或不唯一，保留原映射")
        found = [
            item
            for item in direct
            if item.token == bound.link.cloud_token
            and item.type == bound.link.cloud_type
            and not item.shortcut_info
            and (not item.parent_token or item.parent_token == parent)
            and (
                item.name == bound.link.cloud_name
                if bound.link.cloud_name
                else natural_path(bound.path, item.type, item.name) == bound.path
            )
        ]
        if len(found) != 1:
            raise IdentityChanged("对象已改名、移动或不在任务目录内，未写入")
        if bound.link.cloud_type in {"file", "doc", "docx"} and hasattr(self.links, "object_bindings"):
            from src.services.markdown_identity import owner_candidates

            if ancestors and hasattr(self.links, "bindings_for_objects"):
                rows = await self.links.bindings_for_objects(
                    self.task.id, {*ancestors, bound.link.cloud_token},
                )
                claims = [row for row in rows if row.cloud_token == bound.link.cloud_token]
                for link in rows:
                    folder = Path(link.local_path)
                    if (link.cloud_type != "folder" or link.cloud_token not in ancestors
                            or folder == ancestors[link.cloud_token]):
                        continue
                    if not folder.is_relative_to(self.root) or ".." in folder.parts:
                        raise IdentityChanged("原始目录已不属于本任务，保留原映射")
                    if await walk(folder.relative_to(self.root).parts) == link.cloud_token:
                        raise IdentityChanged("上级目录存在多个直接入口，保留所有映射")
            else:
                claims = await self.links.object_bindings(self.task.id, bound.link.cloud_token)
            if len(claims) > 1:
                target = natural_path(bound.path, bound.link.cloud_type, found[0].name)
                candidates = owner_candidates(
                    [link for link in claims if link.cloud_type == bound.link.cloud_type],
                    target, found[0].name,
                )
                if len(candidates) != 1 or Path(candidates[0].local_path) != bound.path:
                    raise IdentityChanged("云端对象存在多个本地映射，当前路径不能唯一确认")
                # Two paths may rejoin under a duplicated ancestor. Recheck
                # other claimed branches from the root, ignoring actual shortcuts.
                for folder in {
                    Path(link.local_path).parent for link in claims
                    if link.cloud_type == bound.link.cloud_type
                } - {bound.path.parent}:
                    if not folder.is_relative_to(self.root) or ".." in folder.parts:
                        raise IdentityChanged("历史路径不在任务目录下，保留原映射")
                    alternative = await walk(folder.relative_to(self.root).parts)
                    if alternative and (
                        alternative == parent or any(
                            entry.token == bound.link.cloud_token and not entry.shortcut_info
                            for entry in await children(alternative)
                        )
                    ):
                        raise IdentityChanged("同一云端对象存在多个直接入口，保留所有映射")
        return parent, found[0]

    def project_resources(self, staged: Path, local: Path, *, inspect_only: bool = False):
        """Authorize a temporary conversion against its real destination before network I/O."""
        from src.core.sync_path_policy import (
            is_hidden_or_cache_relative_path,
            is_temporary_local_name,
        )
        from src.services.sync_path_mode import (
            allows_resource_download,
            allows_resource_upload,
            projected_download_scope,
        )

        def authorize(target: Path) -> bool:
            if not target.is_relative_to(staged) or not target.resolve().is_relative_to(staged.resolve()):
                return False
            destination = local / target.relative_to(staged)
            if not destination.is_relative_to(self.root):
                return False
            checked_path(self.root, destination.relative_to(self.root).as_posix())
            if is_temporary_local_name(destination.name) or any(
                name.casefold() in {".larksync_trash", "_larksync_md_mirror"}
                for name in destination.relative_to(self.root).parts
            ):
                return False
            if self.ignore_hidden and is_hidden_or_cache_relative_path(destination.relative_to(self.root)):
                return False
            return allows_resource_download(destination, self.task) or (
                inspect_only and allows_resource_upload(destination, self.task)
            )

        return projected_download_scope(authorize)

    def protected_storage(self, bound: BoundFile | None = None) -> Path:
        root = history_dir(self.task.id, bound.path if bound else self.root)
        # Check the storage tree itself as well as any nested task or redirected directory.
        area = root.parent.resolve()
        if any(
            area.is_relative_to(path.resolve()) or path.resolve().is_relative_to(area) for path in self.roots
        ):
            raise WorkspaceError("恢复区与同步目录重叠，请先核对任务目录")
        checked_path(root.parent, root.name + "/recovered/.probe")
        return root

    def recovery_folder(self, bound: BoundFile) -> Path:
        root = self.protected_storage(bound) / "recovered"
        root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="restore-", dir=root))


async def confirmed_member(
    task: SyncTaskItem, link: SyncLinkItem, drive: DriveService, *, links: SyncLinkService | None = None,
) -> tuple[str, DriveFile]:
    """Check live membership for an existing binding without creating a missing parent."""
    workspace = FileWorkspace(task, links or SyncLinkService(), ignore_hidden=False)
    if link.account_id != task.account_id or link.task_id != task.id:
        raise WorkspaceError("文件不属于当前账号或任务")
    relative = Path(link.local_path).relative_to(workspace.root).as_posix()
    path = checked_path(workspace.root, relative)
    return await workspace.member(drive, BoundFile(path, relative, "", link))
