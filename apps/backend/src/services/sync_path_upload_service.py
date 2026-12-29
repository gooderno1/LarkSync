from __future__ import annotations

import time
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger

from src.services.docx_service import DocxService
from src.services.drive_service import DriveService
from src.services.file_uploader import FileUploader
from src.services.transfer_guard import CreationGuard, source_for
from src.services.import_task_service import ImportTaskService
from src.services.path_sanitizer import sanitize_filename, sanitize_path_segment
from src.services.sync_link_service import SyncLinkService
from src.services.sync_runner_state import SyncFileEvent, SyncTaskStatus
from src.services.review_flow import already_reviewed
from src.services.sync_task_service import SyncTaskItem
from src.services.sync_path_mode import path_supports_direction, task_for_path, resource_scope
from src.services.sync_scope import exceeds_upload_limit, in_scope, upload_limit_mib

ShouldIgnorePathFn = Callable[[SyncTaskItem, Path], bool]
ShouldUploadMarkdownDocFn = Callable[[SyncTaskItem], bool]
UploadMarkdownFn = Callable[..., Awaitable[None]]
UploadFileFn = Callable[..., Awaitable[None]]
ResolveCloudParentFn = Callable[..., Awaitable[str]]
GetLocalSignatureFn = Callable[[Path], tuple[str, int, float] | None]
BuildCloudRevisionFn = Callable[[str, float, bool | None, bool | None], str | None]
ListFilesAllFn = Callable[..., Awaitable[list]]
RecordEventFn = Callable[[SyncTaskStatus, SyncFileEvent, SyncTaskItem | None], None]


def upload_limit_message(task: SyncTaskItem) -> str:
    return f"文件超过上传上限 {upload_limit_mib(task)} MiB 或无法确认大小，跳过上传，保留两端内容"


class SyncPathUploadService:
    def __init__(
        self,
        *,
        uploading_paths: set[str],
        link_service: SyncLinkService,
        should_ignore_path: ShouldIgnorePathFn,
        should_upload_markdown_doc: ShouldUploadMarkdownDocFn,
        upload_markdown: UploadMarkdownFn,
        upload_file_callback: UploadFileFn,
        resolve_cloud_parent: ResolveCloudParentFn,
        get_local_signature: GetLocalSignatureFn,
        build_cloud_revision: BuildCloudRevisionFn,
        list_files_all: ListFilesAllFn,
        record_event: RecordEventFn,
    ) -> None:
        self._uploading_paths = uploading_paths
        self._link_service = link_service
        self._should_ignore_path = should_ignore_path
        self._should_upload_markdown_doc = should_upload_markdown_doc
        self._upload_markdown = upload_markdown
        self._upload_file_callback = upload_file_callback
        self._resolve_cloud_parent = resolve_cloud_parent
        self._get_local_signature = get_local_signature
        self._build_cloud_revision = build_cloud_revision
        self._list_files_all = list_files_all
        self._record_event = record_event

    def skip_restricted(
        self, task: SyncTaskItem, status: SyncTaskStatus, path: Path, *, snapshot: Path | None = None,
    ) -> bool:
        """Evaluate the logical path, including the exact bytes about to be sent."""
        if not in_scope(task, path):
            message = "文件不在选定同步范围，跳过上传"
        elif snapshot is not None and exceeds_upload_limit(task, path, size=snapshot.stat().st_size):
            message = upload_limit_message(task)
        elif path_supports_direction(task, path, "upload"):
            return False
        elif exceeds_upload_limit(task, path):
            message = upload_limit_message(task)
        else:
            message = "对象同步方式为仅下载，跳过上传"
        status.skipped_files += 1
        self._record_event(status, SyncFileEvent(path=str(path), status="skipped", message=message), task)
        return True

    async def upload_path(
        self,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        path: Path,
        docx_service: DocxService,
        file_uploader: FileUploader,
        drive_service: DriveService,
        import_task_service: ImportTaskService,
        *,
        force: bool = False,
    ) -> None:
        key = str(path)
        if already_reviewed(path):
            return
        if self.skip_restricted(task, status, path):
            return
        original = task
        task = task_for_path(task, path)
        if key in self._uploading_paths:
            status.skipped_files += 1
            self._record_event(
                status,
                SyncFileEvent(path=key, status="skipped", message="上传中，跳过重复触发"),
                None,
            )
            logger.info("重复上传触发，已跳过: task_id={} path={}", task.id, key)
            return
        self._uploading_paths.add(key)
        try:
            if self._should_ignore_path(task, path):
                status.skipped_files += 1
                self._record_event(
                    status,
                    SyncFileEvent(path=key, status="skipped", message="忽略内部目录"),
                    None,
                )
                return
            if not path.exists() or not path.is_file():
                return
            suffix = path.suffix.lower()
            if suffix == ".md":
                if not self._should_upload_markdown_doc(task):
                    status.skipped_files += 1
                    self._record_event(
                        status,
                        SyncFileEvent(
                            path=key,
                            status="skipped",
                            message="当前 MD 模式为仅下载，跳过 MD 上传",
                        ),
                        None,
                    )
                    logger.info(
                        "跳过 MD 上传（md_sync_mode=download_only）: task_id={} path={}",
                        task.id,
                        path,
                    )
                    return
                with resource_scope(original):
                    await self._upload_markdown(
                        task,
                        status,
                        path,
                        docx_service,
                        file_uploader,
                        drive_service,
                        import_task_service,
                        force=force,
                    )
                return
            await self._upload_file_callback(
                task,
                status,
                path,
                file_uploader,
                drive_service,
                force=force,
            )
        finally:
            self._uploading_paths.discard(key)

    async def upload_file(
        self,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        path: Path,
        file_uploader: FileUploader,
        drive_service: DriveService | None = None,
        *,
        force: bool = False,
    ) -> None:
        link = await self._link_service.get_by_local_path(str(path))
        if already_reviewed(path, link.cloud_token if link else None):
            return
        if link and link.task_id != task.id:
            raise RuntimeError("此路径属于其他任务，未覆盖")
        signature = self._get_local_signature(source_for(path))
        if not signature:
            status.failed_files += 1
            self._record_event(
                status,
                SyncFileEvent(path=str(path), status="failed", message="读取本地文件失败"),
                None,
            )
            return
        file_hash, file_size, file_mtime = signature
        if file_size == 0:
            status.skipped_files += 1
            message = "空文件已跳过：飞书云盘不支持 0 字节文件"
            self._record_event(
                status,
                SyncFileEvent(path=str(path), status="skipped", message=message),
                None,
            )
            logger.info(
                "跳过零字节文件上传: task_id={} path={}",
                task.id,
                path,
            )
            return
        if link:
            if (
                link.local_hash
                and link.local_hash == file_hash
                and (link.local_size is None or link.local_size == file_size)
            ):
                status.skipped_files += 1
                self._record_event(
                    status,
                    SyncFileEvent(path=str(path), status="skipped", message="内容未变化"),
                    None,
                )
                return
        if link and link.cloud_type != "file":
            status.failed_files += 1
            self._record_event(
                status,
                SyncFileEvent(
                    path=str(path),
                    status="failed",
                    message=f"云端类型不支持文件上传: {link.cloud_type}",
                ),
                None,
            )
            return

        from src.services.file_workspace import confirmed_member
        from src.services.markdown_identity import direction_allowed

        async def recheck() -> None:
            if not drive_service or not link:
                raise RuntimeError("无法确认已绑定的云端文件")
            await confirmed_member(task, link, drive_service, links=self._link_service)

        if link:
            if not drive_service or not direction_allowed(task,link,"upload") or link.review_pending:
                raise RuntimeError("当前路径或历史状态不允许更新云端原件")
            parent_token,member = await confirmed_member(task, link, drive_service, links=self._link_service)
        elif drive_service:
            parent_token = await self._resolve_cloud_parent(task, path, drive_service)
        else:
            parent_token = task.cloud_folder_token

        logger.info("上传文件: task_id={} path={} parent={}", task.id, path, parent_token)
        guard = CreationGuard(task.id, path, "file")
        if not link:
            legacy = guard.legacy()
            refusal = None
            if legacy and drive_service and hasattr(self._link_service, "historical_upload_refusal"):
                refusal = await self._link_service.historical_upload_refusal(
                    account=task.account_id, task_id=task.id, path=str(path), started=legacy[1] / 1e9,
                )
            if drive_service and any(
                path.name.casefold() in {
                    obj.name.casefold(), sanitize_filename(obj.name).casefold(), sanitize_path_segment(obj.name).casefold(),
                }
                for obj in await self._list_files_all(drive_service, parent_token)
            ):
                raise RuntimeError("云端存在未确认的同名文件，请先核对同步关系")
            if await self._link_service.get_by_local_path(str(path)) is not None:
                raise RuntimeError("创建前已建立映射，已阻止重复创建")
        # Folder/identity checks may have taken multiple requests. Do not leave
        # a pending-create intent for a write that policy has just disallowed.
        if self.skip_restricted(task, status, path, snapshot=source_for(path)):
            return
        if not link:
            guard.begin(file_hash, rejected=legacy if refusal else None)
        with guard.request():
            result = await file_uploader.publish_snapshot(
                source_for(path), parent_token, existing_token=link.cloud_token if link else None,
                expected_hash=link.local_hash if link else None, expected_size=link.local_size if link else None,
                use_local=force and status.trigger_source == "conflict_resolution",
                **({"remote_name":member.name,"before_commit":recheck} if link else {}),
            )
        from src.services.file_downloader import PUBLISHED_FILE

        if result.file_hash != file_hash or not result.file_token:
            raise RuntimeError("上传回读与源快照不一致，未确认云端版本")
        synced_at = time.time()
        await self._link_service.upsert_link(
            local_path=str(path),
            cloud_token=result.file_token,
            cloud_type="file",
            task_id=task.id,
            updated_at=synced_at,
            cloud_parent_token=parent_token,
            local_hash=file_hash,
            local_size=file_size,
            local_mtime=file_mtime,
            cloud_revision=PUBLISHED_FILE + (result.version or ""),
            cloud_name=member.name if link else path.name,
            cloud_mtime=0.0,  # Local completion time is not a server watermark.
        )
        if not link:
            guard.finish()
        status.completed_files += 1
        self._record_event(status, SyncFileEvent(path=str(path), status="uploaded"), None)


__all__ = ["SyncPathUploadService"]
