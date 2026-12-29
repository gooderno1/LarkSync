from __future__ import annotations

from src.services.sync_runtime import begin_phase, runtime_item

import os
import shutil
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger

from src.core.config import ConfigManager, DeletePolicy
from src.services.docx_revision import parse_revision, read_revision
from src.services.docx_service import DocxService
from src.services.drive_service import DriveFile, DriveService
from src.services.file_downloader import FileDownloader
from src.services.file_workspace import IdentityChanged
from src.services.review_flow import already_reviewed, delete_protected, reserve_for_review
from src.services.sync_block_service import SyncBlockService
from src.services.sync_link_service import SyncLinkItem, SyncLinkService, stream_task_links
from src.services.sync_runner_state import SyncFileEvent, SyncTaskStatus
from src.services.sync_task_service import SyncTaskItem
from src.services.sync_path_mode import can_delete_path
from src.services.sync_tombstone_service import SyncTombstoneService
from src.services.transfer_guard import fingerprint, keep_version, recover_swap

ShouldIgnorePath = Callable[[SyncTaskItem, Path], bool]
RecordEvent = Callable[[SyncTaskStatus, SyncFileEvent, SyncTaskItem | None], None]
CleanupMdMirror = Callable[..., Awaitable[None]]
SilencePath = Callable[..., None]


class SyncDeleteSyncService:
    def __init__(
        self,
        *,
        link_service: SyncLinkService,
        tombstone_service: SyncTombstoneService,
        block_service: SyncBlockService,
        should_ignore_path: ShouldIgnorePath,
        local_trash_dir_name: str,
        docx_service: DocxService | None = None,
        file_downloader: FileDownloader | None = None,
    ) -> None:
        self._docs = docx_service
        self._downloader = file_downloader
        self._link_service = link_service
        self._tombstone_service = tombstone_service
        self._block_service = block_service
        self._should_ignore_path = should_ignore_path
        self._local_trash_dir_name = local_trash_dir_name

    @staticmethod
    def normalize_delete_policy(raw_policy: object) -> DeletePolicy:
        if isinstance(raw_policy, DeletePolicy):
            return raw_policy
        try:
            return DeletePolicy(str(raw_policy))
        except ValueError:
            return DeletePolicy.safe

    def resolve_delete_policy(
        self, task: SyncTaskItem | None = None
    ) -> tuple[DeletePolicy, float]:
        config = ConfigManager.get().config
        policy_raw: object = config.delete_policy
        grace_raw: object = config.delete_grace_minutes
        if task is not None:
            if task.delete_policy:
                policy_raw = task.delete_policy
            if task.delete_grace_minutes is not None:
                grace_raw = task.delete_grace_minutes
        policy = self.normalize_delete_policy(policy_raw)
        grace_minutes = int(grace_raw or 0)
        if grace_minutes < 0:
            grace_minutes = 0
        grace_seconds = float(grace_minutes * 60)
        if policy == DeletePolicy.strict:
            grace_seconds = 0.0
        return policy, grace_seconds

    async def has_pending_tombstones(self, task_id: str) -> bool:
        try:
            pending = await self._tombstone_service.list_pending(
                task_id,
                before=time.time(),
            )
        except Exception:
            logger.exception("读取删除墓碑失败: task_id={}", task_id)
            return False
        return bool(pending)

    async def enqueue_local_delete_tombstone(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        local_path: Path,
        reason: str,
        record_event: RecordEvent,
    ) -> bool:
        policy, grace_seconds = self.resolve_delete_policy(task)
        if policy == DeletePolicy.off:
            return False
        if self.normalize_local_path_key(local_path) == self.normalize_local_path_key(
            task.local_path
        ):
            logger.warning("忽略同步根目录删除事件: task_id={} path={}", task.id, local_path)
            return False
        link = await self._link_service.get_by_local_path(str(local_path))
        if not link or link.pair_role or delete_protected(link):
            return False
        if self._should_ignore_path(task, local_path) or not can_delete_path(
            task, local_path, "upload", is_directory=link.cloud_type == "folder", local_size=link.local_size,
        ):
            return False
        expire_at = time.time() + grace_seconds
        try:
            tombstone = await self._tombstone_service.create_or_refresh(
                task_id=task.id,
                local_path=str(local_path),
                cloud_token=link.cloud_token,
                cloud_type=link.cloud_type,
                source="local",
                reason=reason,
                expire_at=expire_at,
            )
        except Exception:
            logger.exception(
                "写入本地删除墓碑失败: task_id={} path={}",
                task.id,
                local_path,
            )
            return False
        if not getattr(tombstone, "created", True):
            return False
        record_event(
            status,
            SyncFileEvent(
                path=str(local_path),
                status="delete_pending",
                message=f"{reason}，待处理删除同步",
            ),
            task,
        )
        return True

    def _report_missing_reviews(
        self, task: SyncTaskItem, status: SyncTaskStatus, links: list[SyncLinkItem],
        record_event: RecordEvent, *, cloud: set[str] | None = None,
    ) -> None:
        from src.services.markdown_identity import direction_allowed

        for link in links:
            if not link.review_pending:
                continue
            path = Path(link.local_path)
            if already_reviewed(path) or self._should_ignore_path(task, path):
                continue
            if not direction_allowed(task, link, "download" if cloud is not None else "upload"):
                continue
            if cloud is None:
                try:
                    path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    continue
            elif link.cloud_token in cloud:
                continue
            reserve_for_review(path)
            status.total_files += 1
            record_event(status, SyncFileEvent(
                path=str(path), status="identity_review",
                message="旧文档的一侧缺失，已保留现有内容和映射，未联动删除",
            ), task)

    async def enqueue_missing_local_deletes(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        record_event: RecordEvent,
    ) -> None:
        policy, grace_seconds = self.resolve_delete_policy(task)
        root = Path(task.local_path)
        if not root.exists() or not root.is_dir():
            logger.warning(
                "同步根目录不存在，跳过本地缺失删除判定: task_id={} path={}",
                task.id,
                root,
            )
            return
        if policy == DeletePolicy.off:
            if hasattr(self._link_service, "pending_reviews"):
                pending = await self._link_service.pending_reviews(task.id)
                self._report_missing_reviews(task, status, pending, record_event)
            return
        links = await self._link_service.list_by_task(task.id)
        if not links:
            return
        self._report_missing_reviews(task, status, links, record_event)
        expire_at = time.time() + grace_seconds
        missing_folder_roots: list[str] = []
        sorted_links = sorted(links, key=lambda item: len(Path(item.local_path).parts))
        for link in sorted_links:
            if link.pair_role or delete_protected(link):
                continue
            local_path = Path(link.local_path)
            if self._should_ignore_path(task, local_path) or not can_delete_path(
                task, local_path, "upload", is_directory=link.cloud_type == "folder", local_size=link.local_size,
            ):
                continue
            if local_path.exists():
                continue
            is_descendant_of_missing_folder = any(
                self.is_same_or_descendant_path(link.local_path, folder_root)
                and self.normalize_local_path_key(link.local_path)
                != self.normalize_local_path_key(folder_root)
                for folder_root in missing_folder_roots
            )
            if is_descendant_of_missing_folder:
                continue
            if link.updated_at <= 0 and not link.local_hash:
                continue
            try:
                tombstone = await self._tombstone_service.create_or_refresh(
                    task_id=task.id,
                    local_path=link.local_path,
                    cloud_token=link.cloud_token,
                    cloud_type=link.cloud_type,
                    source="local",
                    reason="检测到本地已删除",
                    expire_at=expire_at,
                )
            except Exception:
                logger.exception(
                    "写入本地删除墓碑失败: task_id={} path={}",
                    task.id,
                    link.local_path,
                )
                continue
            if getattr(tombstone, "created", True):
                record_event(
                    status,
                    SyncFileEvent(
                        path=link.local_path,
                        status="delete_pending",
                        message="检测到本地已删除，待处理删除同步",
                    ),
                    task,
                )
            if link.cloud_type == "folder":
                missing_folder_roots.append(link.local_path)

    async def enqueue_cloud_missing_deletes(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        persisted_links: list[SyncLinkItem],
        cloud_paths: set[str],
        known_cloud_tokens: set[str] | None = None,
        record_event: RecordEvent,
    ) -> None:
        policy, grace_seconds = self.resolve_delete_policy(task)
        if known_cloud_tokens is not None:
            self._report_missing_reviews(
                task, status, persisted_links, record_event, cloud=known_cloud_tokens,
            )
        if policy == DeletePolicy.off:
            return
        expire_at = time.time() + grace_seconds
        cloud_path_keys = {self.normalize_local_path_key(path) for path in cloud_paths}
        missing_folder_roots: list[str] = []
        sorted_links = sorted(
            persisted_links,
            key=lambda item: len(Path(item.local_path).parts),
        )
        for link in sorted_links:
            if link.pair_role or delete_protected(link):
                continue
            if self._should_ignore_path(task, Path(link.local_path)):
                continue
            if not can_delete_path(
                task, Path(link.local_path), "download",
                is_directory=link.cloud_type == "folder", local_size=link.local_size,
            ):
                continue
            if (
                known_cloud_tokens
                and link.cloud_token
                and link.cloud_token in known_cloud_tokens
            ):
                continue
            if self.normalize_local_path_key(link.local_path) in cloud_path_keys:
                continue
            is_descendant_of_missing_folder = any(
                self.is_same_or_descendant_path(link.local_path, folder_root)
                and self.normalize_local_path_key(link.local_path)
                != self.normalize_local_path_key(folder_root)
                for folder_root in missing_folder_roots
            )
            if is_descendant_of_missing_folder:
                continue
            try:
                tombstone = await self._tombstone_service.create_or_refresh(
                    task_id=task.id,
                    local_path=link.local_path,
                    cloud_token=link.cloud_token,
                    cloud_type=link.cloud_type,
                    source="cloud",
                    reason="检测到云端已删除",
                    expire_at=expire_at,
                )
            except Exception:
                logger.exception(
                    "写入云端删除墓碑失败: task_id={} path={}",
                    task.id,
                    link.local_path,
                )
                continue
            if getattr(tombstone, "created", True):
                record_event(
                    status,
                    SyncFileEvent(
                        path=link.local_path,
                        status="delete_pending",
                        message="检测到云端已删除，待处理本地删除",
                    ),
                    task,
                )
            if link.cloud_type == "folder":
                missing_folder_roots.append(link.local_path)

    async def process_pending_deletes(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        drive_service: DriveService,
        record_event: RecordEvent,
        cleanup_md_mirror_copy: CleanupMdMirror | None = None,
        silence_path: SilencePath,
        known_cloud_tokens: set[str] | None = None,
    ) -> None:
        retry_delay_seconds = 300.0
        policy, _ = self.resolve_delete_policy(task)
        try:
            pending = await self._tombstone_service.list_pending(
                task.id,
                before=time.time(),
            )
        except Exception:
            logger.exception("查询待处理删除墓碑失败: task_id={}", task.id)
            return
        if not pending:
            return
        begin_phase("deleting", total=len(pending))
        if policy == DeletePolicy.off:
            for tombstone in pending:
                with runtime_item(tombstone.local_path):
                    await self._tombstone_service.mark_status(
                        tombstone.id,
                        status="cancelled",
                        reason="删除同步已关闭",
                    )
            return

        # Missing aliases, ignored paths and folders still claim ownership. Read
        # the whole scoped group once, before any destructive operation. If the
        # enumeration fails propagate the error instead of inferring uniqueness.
        ownership = Counter(
            [row.cloud_token async for row in stream_task_links(self._link_service, task.id)
             if row.cloud_token]
        )
        delete_file = getattr(drive_service, "delete_file", None)
        for tombstone in pending:
            with runtime_item(tombstone.local_path):
                local_path = Path(tombstone.local_path)
                try:
                    if self._should_ignore_path(task, local_path):
                        await self._tombstone_service.mark_status(
                            tombstone.id,
                            status="cancelled",
                            reason="路径已加入忽略目录",
                        )
                        record_event(
                            status,
                            SyncFileEvent(
                                path=tombstone.local_path,
                                status="skipped",
                                message="路径已加入忽略目录，取消删除联动",
                            ),
                            task,
                        )
                        continue
                    binding = await self._link_service.get_by_local_path(tombstone.local_path)
                    if (binding is None or binding.task_id != task.id
                            or binding.cloud_token != tombstone.cloud_token
                            or binding.cloud_type != tombstone.cloud_type
                            or not local_path.resolve().is_relative_to(Path(task.local_path).resolve())
                            or local_path.is_symlink()):
                        await self._tombstone_service.mark_status(
                            tombstone.id, status="cancelled", reason="同步关系变化，取消旧删除请求",
                        )
                        continue
                    from src.services.markdown_identity import direction_allowed
                    direction = "upload" if tombstone.source == "local" else "download"
                    # Re-evaluate current policy before recovery or recursive traversal. A
                    # vanished file still has a size in its last verified binding.
                    if not can_delete_path(
                        task, local_path, direction,
                        is_directory=binding.cloud_type == "folder", local_size=binding.local_size,
                    ):
                        await self._tombstone_service.mark_status(
                            tombstone.id, status="cancelled", reason="当前对象同步规则禁止该方向删除",
                        )
                        record_event(
                            status,
                            SyncFileEvent(path=str(local_path), status="skipped", message="对象规则已变更，取消删除联动"),
                            task,
                        )
                        continue
                    multiple = ownership[binding.cloud_token] > 1
                    blocked = delete_protected(binding) or bool(binding.pair_role) or not direction_allowed(task,binding,direction)
                    if tombstone.cloud_type == "folder":
                        async for child in stream_task_links(self._link_service,task.id):
                            if Path(child.local_path).is_relative_to(local_path) and (
                                ownership[child.cloud_token] > 1 or delete_protected(child)
                                or bool(child.pair_role) or not direction_allowed(task,child,direction)
                                or not can_delete_path(
                                    task, Path(child.local_path), direction,
                                    is_directory=child.cloud_type == "folder", local_size=child.local_size,
                                )
                            ):
                                multiple = multiple or ownership[child.cloud_token] > 1
                                blocked = True
                                break
                    if multiple:
                        reason = "云端文件仍绑定到其他本地路径"
                        await self._tombstone_service.mark_status(
                            tombstone.id, status="cancelled", reason=reason,
                        )
                        record_event(status, SyncFileEvent(
                            path=tombstone.local_path, status="identity_review",
                            message=f"{reason}，已取消删除联动",
                        ), task)
                        continue
                    if blocked:
                        if delete_protected(binding) and not already_reviewed(local_path):
                            reserve_for_review(local_path)
                            record_event(status, SyncFileEvent(
                                path=tombstone.local_path, status="identity_review",
                                message="历史映射受保护，已取消删除请求",
                            ), task)
                        await self._tombstone_service.mark_status(
                            tombstone.id,status="cancelled",reason="旧映射待核对或原始路径受保护，取消删除",
                        )
                        continue
                    if tombstone.cloud_type != "folder":
                        recover_swap(task.id, local_path)
                    if tombstone.source == "cloud" and known_cloud_tokens is None:
                        # The upload path did not perform a complete remote scan.
                        continue
                    if tombstone.source == "local":
                        if local_path.exists():
                            await self._tombstone_service.mark_status(
                                tombstone.id,
                                status="cancelled",
                                reason="本地文件已恢复",
                            )
                            continue
                        if tombstone.cloud_token:
                            if not callable(delete_file):
                                await self._tombstone_service.mark_status(
                                    tombstone.id,
                                    status="failed",
                                    reason="当前 DriveService 不支持云端删除",
                                    expire_at=time.time() + retry_delay_seconds,
                                )
                                record_event(
                                    status,
                                    SyncFileEvent(
                                        path=tombstone.local_path,
                                        status="delete_failed",
                                        message="云端删除失败：当前 DriveService 不支持删除接口",
                                    ),
                                    task,
                                )
                                continue
                            from src.services.file_workspace import confirmed_member
                            parent, remote = await confirmed_member(
                                task, binding, drive_service, links=self._link_service,
                            )
                            if binding.cloud_type == "folder":
                                await self._confirm_folder_members(task, binding, drive_service)
                            else:
                                await self._confirm_version(binding, remote)
                            # Version reads can take time. A moved object or replaced
                            # binding must not inherit the old request while we wait.
                            new_parent, fresh = await confirmed_member(
                                task, binding, drive_service, links=self._link_service,
                            )
                            if ((new_parent, fresh.name, fresh.modified_time)
                                    != (parent, remote.name, remote.modified_time)
                                    or await self._link_service.get_by_local_path(tombstone.local_path) != binding):
                                raise IdentityChanged("删除前对象或映射已变化，保留云端内容")
                            # 列目录和网络重试可能跨过一次完整的原子保存。不可读不能等同缺失。
                            try:
                                local_path.lstat()
                            except FileNotFoundError:
                                if not Path(task.local_path).is_dir():
                                    raise OSError("本地根目录不可用，暂缓云端删除") from None
                            else:
                                await self._tombstone_service.mark_status(
                                    tombstone.id, status="cancelled", reason="核对期间本地文件已恢复",
                                )
                                continue
                            try:
                                await delete_file(tombstone.cloud_token, tombstone.cloud_type)
                            except Exception as exc:
                                if self.is_cloud_already_deleted_error(exc):
                                    logger.info(
                                        "云端文件已不存在，按幂等成功处理: token={} type={} path={}",
                                        tombstone.cloud_token,
                                        tombstone.cloud_type,
                                        tombstone.local_path,
                                    )
                                else:
                                    raise
                        await self.cleanup_deleted_state(
                            task_id=task.id,
                            local_path=tombstone.local_path,
                            cloud_token=tombstone.cloud_token,
                            recursive=tombstone.cloud_type == "folder",
                        )
                        await self._tombstone_service.mark_status(
                            tombstone.id,
                            status="executed",
                        )
                        record_event(
                            status,
                            SyncFileEvent(
                                path=tombstone.local_path,
                                status="deleted",
                                message="已删除云端文件并清理映射",
                            ),
                            task,
                        )
                        continue

                    if known_cloud_tokens and tombstone.cloud_token:
                        if tombstone.cloud_token in known_cloud_tokens:
                            await self._tombstone_service.mark_status(
                                tombstone.id,
                                status="cancelled",
                                reason="云端文件已恢复",
                            )
                            continue

                    if local_path.exists():
                        # Even strict propagation must preserve a locally edited file
                        # and must never recursively delete an unverified tree.
                        if local_path.is_dir():
                            protected = any(local_path.iterdir())
                        else:
                            protected = not binding.local_hash or fingerprint(local_path) != binding.local_hash
                        if protected:
                            await self._tombstone_service.mark_status(
                                tombstone.id, status="cancelled", reason="本地内容尚未确认，保留原文件",
                            )
                            record_event(status, SyncFileEvent(path=str(local_path), status="skipped",
                                                               message="云端文件已缺失，保留本地修改"), task)
                            continue
                        if local_path.is_file():
                            keep_version(task.id, local_path, local_path, binding.local_hash)
                        moved_to = self.move_to_local_trash(task, local_path, silence_path=silence_path)
                        local_message = f"本地文件已移入回收目录: {moved_to}"
                    else:
                        local_message = "本地文件已不存在"

                    await self.cleanup_deleted_state(
                        task_id=task.id,
                        local_path=tombstone.local_path,
                        cloud_token=tombstone.cloud_token,
                        recursive=tombstone.cloud_type == "folder",
                    )
                    await self._tombstone_service.mark_status(
                        tombstone.id,
                        status="executed",
                    )
                    record_event(
                        status,
                        SyncFileEvent(
                            path=tombstone.local_path,
                            status="deleted",
                            message=local_message,
                        ),
                        task,
                    )
                except IdentityChanged as exc:
                    await self._tombstone_service.mark_status(
                        tombstone.id, status="cancelled", reason=str(exc),
                    )
                    record_event(status, SyncFileEvent(
                        path=tombstone.local_path, status="identity_review",
                        message=f"已取消删除联动。{exc}",
                    ), task)
                except Exception as exc:
                    await self._tombstone_service.mark_status(
                        tombstone.id,
                        status="failed",
                        reason=str(exc),
                        expire_at=time.time() + retry_delay_seconds,
                    )
                    record_event(
                        status,
                        SyncFileEvent(
                            path=tombstone.local_path,
                            status="delete_failed",
                            message=str(exc),
                        ),
                        task,
                    )
                    logger.warning(
                        "处理删除墓碑失败: task_id={} source={} path={} error={}",
                        task.id,
                        tombstone.source,
                        tombstone.local_path,
                        exc,
                    )

    async def _confirm_version(self, link: SyncLinkItem, item: DriveFile) -> None:
        """An object ID survives edits. Deletion requires the last confirmed version too."""
        from src.services.file_downloader import PUBLISHED_FILE

        stamp = item.modified_time or ""
        published_file = link.cloud_type == "file" and (link.cloud_revision or "").startswith(PUBLISHED_FILE)
        publication = published_file or (link.cloud_type in {"doc", "docx"} and parse_revision(link.cloud_revision))
        if (not link.local_hash or not stamp.isdecimal() or len(stamp) > 19
                or not (link.cloud_mtime or (link.cloud_mtime == 0 and publication))):
            raise IdentityChanged("无法核对云端修改时间或缺少原始摘要")
        modified = float(stamp)
        while modified >= 1e11:
            modified /= 1000
        if modified <= 0 or (link.cloud_mtime and modified != link.cloud_mtime):
            raise IdentityChanged("云端对象已更新，保留云端内容")
        if link.cloud_type in {"doc", "docx"}:
            baseline = parse_revision(link.cloud_revision)
            if not baseline:
                raise IdentityChanged("缺少已核对的文档修订号")
            docs = self._docs or DocxService()
            try:
                revision = await read_revision(docs, link.cloud_token)
                if type(revision) is not int or revision != baseline:
                    raise IdentityChanged("文档修订号已变化或无法核对")
            finally:
                if self._docs is None:
                    await docs.close()
        elif link.cloud_type == "file":
            reader = self._downloader or FileDownloader()
            try:
                version = link.cloud_revision[len(PUBLISHED_FILE):] if published_file and link.cloud_revision else ""
                if not await reader.matches_file(
                    link.cloud_token, expected_hash=link.local_hash, expected_size=link.local_size,
                    **({"expected_version": version} if version else {}),
                ):
                    raise IdentityChanged("飞书文件内容已变化，保留云端内容")
            finally:
                if self._downloader is None:
                    await reader.close()
        else:
            raise IdentityChanged("该类型缺少可核对的云端版本，保留云端内容")

    async def _confirm_folder_members(
        self, task: SyncTaskItem, folder: SyncLinkItem, drive: DriveService,
    ) -> None:
        """A folder delete also acts on descendants moved into it since the last scan."""
        from src.services.file_workspace import cloud_children
        from src.services.markdown_identity import direction_allowed, natural_path

        local = Path(folder.local_path)
        by_token: dict[str, SyncLinkItem] = {}
        async for child in stream_task_links(self._link_service, task.id):
            if Path(child.local_path).is_relative_to(local):
                if child.cloud_token in by_token:
                    raise IdentityChanged("目录存在多重映射，保留云端目录")
                by_token[child.cloud_token] = child
        pending = [folder]
        listings = {}
        seen = {folder.cloud_token}
        while pending:
            parent = pending.pop()
            entries = await cloud_children(drive, parent.cloud_token)
            listings[parent.cloud_token] = entries
            for item in entries:
                link = by_token.get(item.token)
                if not link or item.token in seen or item.shortcut_info:
                    raise IdentityChanged("云端目录包含新成员或身份不明的对象")
                seen.add(item.token)
                path = Path(link.local_path)
                if (
                    link.cloud_type != item.type or link.cloud_parent_token != parent.cloud_token
                    or (item.parent_token and item.parent_token != parent.cloud_token)
                    or path.parent != Path(parent.local_path)
                    or (link.cloud_name != item.name if link.cloud_name else
                        natural_path(path, item.type, item.name) != path)
                    or delete_protected(link) or link.pair_role or link.via_shortcut
                    or not direction_allowed(task, link, "upload")
                    or not can_delete_path(
                        task, path, "upload", is_directory=link.cloud_type == "folder", local_size=link.local_size,
                    )
                ):
                    raise IdentityChanged("云端目录中有变动或受保护的对象")
                if item.type == "folder":
                    pending.append(link)
                    continue
                await self._confirm_version(link, item)
        for token, original in reversed(listings.items()):
            if sorted(await cloud_children(drive, token), key=lambda item: item.token) != sorted(
                original, key=lambda item: item.token,
            ):
                raise IdentityChanged("删除前云端目录成员已变化，保留整个目录")

    async def cleanup_deleted_state(
        self,
        *,
        task_id: str,
        local_path: str,
        cloud_token: str | None,
        recursive: bool = False,
    ) -> None:
        cleanup_targets: list[tuple[str, str | None]] = []
        if recursive:
            try:
                links = await self._link_service.list_by_task(task_id)
            except Exception:
                logger.exception("查询递归清理同步映射失败: task_id={}", task_id)
                links = []
            for link in links:
                if self.is_same_or_descendant_path(link.local_path, local_path):
                    cleanup_targets.append((link.local_path, link.cloud_token))
        if not cleanup_targets:
            link = await self._link_service.get_by_local_path(local_path)
            token = cloud_token or (link.cloud_token if link else None)
            cleanup_targets.append((local_path, token))

        seen_paths: set[str] = set()
        for target_path, target_token in cleanup_targets:
            normalized = self.normalize_local_path_key(target_path)
            if normalized in seen_paths:
                continue
            seen_paths.add(normalized)
            token = target_token or cloud_token
            try:
                await self._link_service.delete_by_local_path(target_path)
            except Exception:
                logger.exception("清理同步映射失败: {}", target_path)
            if token:
                try:
                    await self._block_service.replace_blocks(target_path, token, [])
                except Exception:
                    logger.exception(
                        "清理块级映射失败: path={} token={}",
                        target_path,
                        token,
                    )

    async def find_active_link_for_cloud_token(
        self,
        *,
        task: SyncTaskItem,
        cloud_token: str,
        excluding_local_path: str,
    ) -> SyncLinkItem | None:
        excluded = self.normalize_local_path_key(excluding_local_path)
        try:
            links = await self._link_service.list_by_task(task.id)
        except Exception:
            logger.exception("查询同步映射失败: task_id={} token={}", task.id, cloud_token)
            return None
        for link in links:
            if link.cloud_token != cloud_token:
                continue
            if self.normalize_local_path_key(link.local_path) == excluded:
                continue
            candidate = Path(link.local_path)
            if not candidate.exists():
                continue
            if self._should_ignore_path(task, candidate):
                continue
            return link
        return None

    @staticmethod
    def normalize_local_path_key(path: str | Path) -> str:
        return os.path.normcase(os.path.normpath(str(path)))

    @classmethod
    def is_same_or_descendant_path(
        cls,
        path: str | Path,
        ancestor: str | Path,
    ) -> bool:
        normalized_path = cls.normalize_local_path_key(path)
        normalized_ancestor = cls.normalize_local_path_key(ancestor)
        if normalized_path == normalized_ancestor:
            return True
        try:
            return (
                os.path.commonpath([normalized_path, normalized_ancestor])
                == normalized_ancestor
            )
        except ValueError:
            return False

    def move_to_local_trash(
        self,
        task: SyncTaskItem,
        local_path: Path,
        *,
        silence_path: SilencePath,
    ) -> Path:
        root = Path(task.local_path)
        trash_root = root / self._local_trash_dir_name
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            relative = local_path.relative_to(root)
        except ValueError:
            relative = Path(local_path.name)
        candidate = trash_root / timestamp / relative
        candidate.parent.mkdir(parents=True, exist_ok=True)
        target = candidate
        if target.exists():
            index = 1
            while True:
                if target.suffix:
                    name = f"{target.stem}.{index}{target.suffix}"
                else:
                    name = f"{target.name}.{index}"
                alt = target.with_name(name)
                if not alt.exists():
                    target = alt
                    break
                index += 1
        silence_path(task.id, local_path, ttl_seconds=60.0)
        silence_path(task.id, target, ttl_seconds=60.0)
        shutil.move(str(local_path), str(target))
        return target

    @staticmethod
    def is_cloud_already_deleted_error(exc: Exception) -> bool:
        lowered = str(exc).lower()
        markers = (
            "file has been delete",
            "file already deleted",
            "file not found",
            "resource not found",
            "not found. token=",
            "not exist",
        )
        return any(marker in lowered for marker in markers)


__all__ = ["SyncDeleteSyncService"]
