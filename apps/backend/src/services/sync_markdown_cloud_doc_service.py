from __future__ import annotations

from src.services.transfer_guard import CreationGuard, source_for, signature
from src.services.sync_link_service import SyncLinkItem

import time
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger

from src.services.drive_service import DriveFile, DriveService
from src.services.file_uploader import FileUploader
from src.services.import_task_service import ImportTaskError, ImportTaskService
from src.services.sync_runner_state import SyncFileEvent, SyncTaskStatus
from src.services.sync_task_service import SyncTaskItem

ResolveCloudParent = Callable[[SyncTaskItem, Path, DriveService], Awaitable[str]]
FindExistingDocByName = Callable[..., Awaitable[str | None]]
ListFolderTokens = Callable[[DriveService, str], Awaitable[set[str]]]
ListFilesAll = Callable[[DriveService, str], Awaitable[list[DriveFile]]]
ParseMtime = Callable[[str | int | float | None], float]
RecordEvent = Callable[[SyncTaskStatus, SyncFileEvent, SyncTaskItem | None], None]


class SyncMarkdownCloudDocService:
    def __init__(
        self,
        *,
        resolve_cloud_parent: ResolveCloudParent,
        find_existing_doc_by_name: FindExistingDocByName,
        list_folder_tokens: ListFolderTokens,
        list_files_all: ListFilesAll,
        parse_mtime: ParseMtime,
    ) -> None:
        self._resolve_cloud_parent = resolve_cloud_parent
        self._find_existing_doc_by_name = find_existing_doc_by_name
        self._list_folder_tokens = list_folder_tokens
        self._list_files_all = list_files_all
        self._parse_mtime = parse_mtime

    async def create_cloud_doc_for_markdown(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        path: Path,
        file_uploader: FileUploader,
        drive_service: DriveService,
        import_task_service: ImportTaskService,
        record_event: RecordEvent,
    ) -> tuple[SyncLinkItem | None, bool]:
        suffix = path.suffix.lower().lstrip(".")
        if not suffix:
            record_event(
                status,
                SyncFileEvent(
                    path=str(path),
                    status="failed",
                    message="Markdown 文件缺少扩展名",
                ),
                task,
            )
            return None, False

        parent_token = await self._resolve_cloud_parent(task, path, drive_service)
        existing_doc_token = await self._find_existing_doc_by_name(
            drive_service=drive_service,
            folder_token=parent_token,
            expected_name=path.stem,
        )
        if existing_doc_token:
            record_event(status, SyncFileEvent(
                path=str(path), status="failed", message="同名文档没有已确认的绑定，已保留双方",
            ), task)
            return None, False

        record_event(
            status,
            SyncFileEvent(path=str(path), status="creating", message="创建云端文档"),
            task,
        )
        created_doc = await self.import_markdown_doc(
            task=task,
            status=status,
            path=path,
            parent_token=parent_token,
            file_uploader=file_uploader,
            drive_service=drive_service,
            import_task_service=import_task_service,
            record_event=record_event,
        )
        if not created_doc:
            return None, False

        cloud_mtime = self.resolve_created_doc_mtime(created_doc, None, parse_mtime=self._parse_mtime)
        # The temporary binding is only committed after every required step succeeds.
        link = SyncLinkItem(
            local_path=str(path), cloud_token=created_doc.token, cloud_type="docx",
            task_id=task.id, updated_at=cloud_mtime, cloud_parent_token=parent_token,
            cloud_mtime=cloud_mtime if created_doc.modified_time and created_doc.modified_time.isdecimal() else 0.0,
        )
        record_event(
            status,
            SyncFileEvent(path=str(path), status="created", message="云端文档已创建"),
            task,
        )
        return link, True

    async def import_markdown_doc(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        path: Path,
        parent_token: str,
        file_uploader: FileUploader,
        drive_service: DriveService,
        import_task_service: ImportTaskService,
        record_event: RecordEvent,
    ) -> DriveFile | None:
        suffix = path.suffix.lower().lstrip(".")
        if not suffix:
            record_event(
                status,
                SyncFileEvent(
                    path=str(path),
                    status="failed",
                    message="Markdown 文件缺少扩展名",
                ),
                task,
            )
            return None

        existing_tokens = await self._list_folder_tokens(drive_service, parent_token)
        source_file_token: str | None = None
        guard = CreationGuard(task.id, path, "docx")
        guard.begin(signature(source_for(path))[0])
        try:
            with guard.request():
                upload = await file_uploader.upload_file(
                    file_path=source_for(path),
                    parent_node=parent_token,
                    parent_type="explorer",
                    record_db=False,
                )
            if upload.file_token in existing_tokens:
                raise ImportTaskError("导入源文件身份与已有对象冲突")
            source_file_token = upload.file_token
            job = await import_task_service.create_import_task(
                file_extension=suffix, file_token=source_file_token,
                mount_key=parent_token, file_name=path.stem, doc_type="docx",
            )
            token = await import_task_service.wait_for_result(job.ticket)
            if token in existing_tokens or token == source_file_token:
                raise ImportTaskError("导入目标与既有身份冲突")
            files = await self._list_files_all(drive_service, parent_token)
            created = next((item for item in files if item.token == token and item.type == "docx"), None)
            if not created:
                raise ImportTaskError("尚不能核对导入结果与目标目录，未更新映射")
            await self.cleanup_import_source_file(
                drive_service=drive_service, source_file_token=source_file_token,
                task_id=task.id, parent_token=parent_token, source_name=path.name,
            )
            return created
        except Exception as exc:
            record_event(status, SyncFileEvent(path=str(path), status="failed", message=str(exc)), task)
            return None

    async def cleanup_import_source_file(
        self,
        *,
        drive_service: DriveService,
        source_file_token: str | None,
        task_id: str,
        parent_token: str,
        source_name: str,
    ) -> None:
        token = (source_file_token or "").strip()
        if not token:
            return
        delete_file = getattr(drive_service, "delete_file", None)
        if not callable(delete_file):
            return
        try:
            await delete_file(token, "file")
            logger.info(
                "清理导入源文件成功: task_id={} parent={} file={} token={}",
                task_id,
                parent_token,
                source_name,
                token,
            )
        except Exception as exc:
            logger.warning(
                "清理导入源文件失败: task_id={} parent={} file={} token={} error={}",
                task_id,
                parent_token,
                source_name,
                token,
                exc,
            )

    @staticmethod
    def resolve_created_doc_mtime(
        created_doc: DriveFile,
        fallback_local_mtime: float | None,
        *,
        parse_mtime: ParseMtime,
    ) -> float:
        modified_time = created_doc.modified_time
        if modified_time is not None:
            try:
                return parse_mtime(modified_time)
            except Exception:
                logger.warning(
                    "解析新建云端文档 modified_time 失败，改用本地/当前时间兜底: token={} modified_time={}",
                    created_doc.token,
                    modified_time,
                )
        return max(float(fallback_local_mtime or 0.0), time.time())


__all__ = ["SyncMarkdownCloudDocService"]
