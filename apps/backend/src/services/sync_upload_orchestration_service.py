from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from loguru import logger

from src.core.error_text import describe_exception
from src.services.docx_service import DocxService
from src.services.drive_service import DriveService
from src.services.file_uploader import FileUploader, UploadRejected
from src.services.upload_limits import QUOTA, QuotaDelay
from src.services.file_workspace import IdentityChanged
from src.services.review_flow import already_reviewed
from src.services.import_task_service import ImportTaskService
from src.services.sync_markdown_upload_service import RestrictedReferenceError
from src.services.sync_runner_state import SyncFileEvent, SyncTaskStatus
from src.services.sync_runtime import begin_phase, observe_item, advance_item, discover_items
from src.services.sync_task_service import SyncTaskItem

PrefillLinksFn = Callable[..., Awaitable[None]]
EnqueueMissingLocalDeletesFn = Callable[..., Awaitable[None]]
IterLocalFilesFn = Callable[[SyncTaskItem], Iterable[Path]]
UploadPathFn = Callable[..., Awaitable[None]]
ProcessPendingDeletesFn = Callable[..., Awaitable[None]]
RecordEventFn = Callable[[SyncTaskStatus, SyncFileEvent, SyncTaskItem | None], None]


@dataclass
class UploadRuntimeServices:
    docx_service: DocxService
    file_uploader: FileUploader
    drive_service: DriveService
    import_task_service: ImportTaskService
    owned_services: list[Any]


class SyncUploadOrchestrationService:
    def __init__(
        self,
        *,
        prefill_links_from_cloud: PrefillLinksFn,
        enqueue_missing_local_deletes: EnqueueMissingLocalDeletesFn,
        iter_local_files: IterLocalFilesFn,
        upload_path: UploadPathFn,
        process_pending_deletes: ProcessPendingDeletesFn,
        record_event: RecordEventFn,
        requeue: Callable[[str, Path], None] | None = None,
    ) -> None:
        self._prefill_links_from_cloud = prefill_links_from_cloud
        self._enqueue_missing_local_deletes = enqueue_missing_local_deletes
        self._iter_local_files = iter_local_files
        self._upload_path = upload_path
        self._process_pending_deletes = process_pending_deletes
        self._record_event = record_event
        self._requeue = requeue
        self._quota: dict[str, QuotaDelay] = {}

    def quota_blocked(self, account: str) -> bool:
        delay = self._quota.get(account)
        return delay is not None and time.monotonic() < delay.until

    def _defer(self, task: SyncTaskItem, status: SyncTaskStatus, paths: list[Path]) -> None:
        status.quota_deferred = True
        # An override is a one-shot decision. Never queue it as an automatic override.
        if task.enabled and status.trigger_source != "conflict_resolution" and self._requeue:
            for path in paths:
                self._requeue(task.id, path)
        remaining = len(paths) - 1
        if remaining:
            self._record_event(status, SyncFileEvent(
                path=task.local_path, status="quota_deferred",
                message=f"飞书空间不足，本批另有 {remaining} 项未尝试，稍后再检查",
            ), task)

    async def run_upload(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        runtime: UploadRuntimeServices,
        allow_deletes: bool = True,
    ) -> None:
        try:
            begin_phase("scanning_cloud", direction="upload")
            if task.sync_mode == "upload_only" or any(rule.sync_mode == "upload_only" for rule in task.path_sync_rules):
                await self._prefill_links_from_cloud(task, runtime.drive_service)
            if allow_deletes:
                await self._enqueue_missing_local_deletes(task=task, status=status)
            begin_phase("scanning_local", direction="upload")
            def collect_files() -> list[Path]:
                files = []
                for path in self._iter_local_files(task):
                    if already_reviewed(path):
                        continue
                    files.append(path)
                    discover_items(phase="scanning_local")
                return files

            files = await asyncio.to_thread(collect_files)
            # Never create an attachment implicitly. Let scheduled originals finish first.
            files.sort(key=lambda p: p.suffix.lower() == ".md")
            logger.info("上传阶段: task_id={} files={}", task.id, len(files))
            status.total_files += len(files)
            begin_phase("uploading", direction="upload", total=len(files))
            for index, path in enumerate(files):
                observe_item(str(path))
                quota_hit = await self._upload_with_guard(
                    task=task,
                    status=status,
                    path=path,
                    runtime=runtime,
                    force=False,
                )
                advance_item()
                if quota_hit:
                    self._defer(task, status, files[index:])
                    return
            if allow_deletes:
                begin_phase("deleting", direction="upload")
                await self._process_pending_deletes(
                    task=task,
                    status=status,
                    drive_service=runtime.drive_service,
                )
        finally:
            await self._close_owned_services(runtime)

    async def run_upload_paths(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        paths: Iterable[Path],
        runtime: UploadRuntimeServices,
        claim: Callable[[Path], bool] | None = None,
        allow_deletes: bool = True,
        force_paths: set[str] | None = None,
    ) -> None:
        try:
            begin_phase("scanning_cloud", direction="upload")
            candidates = list(paths)
            if task.sync_mode == "upload_only" or any(rule.sync_mode == "upload_only" for rule in task.path_sync_rules):
                if claim is not None and candidates and status.trigger_source == "scheduled_upload":
                    await self._prefill_links_from_cloud(task, runtime.drive_service, targets=candidates)
                else:
                    await self._prefill_links_from_cloud(task, runtime.drive_service)
            if allow_deletes:
                await self._enqueue_missing_local_deletes(task=task, status=status)
            path_list = [path for path in candidates if not already_reviewed(path)]
            path_list.sort(key=lambda p: p.suffix.lower() == ".md")
            status.total_files += len(path_list)
            begin_phase("uploading", direction="upload", total=len(path_list))
            for index, path in enumerate(path_list):
                if claim is not None and not claim(path):
                    status.total_files -= 1
                    advance_item()
                    continue
                observe_item(str(path))
                quota_hit = await self._upload_with_guard(
                    task=task,
                    status=status,
                    path=path,
                    runtime=runtime,
                    force=bool(force_paths and str(path) in force_paths),
                )
                advance_item()
                if quota_hit:
                    self._defer(task, status, path_list[index:])
                    return
            if allow_deletes:
                begin_phase("deleting", direction="upload")
                await self._process_pending_deletes(
                    task=task,
                    status=status,
                    drive_service=runtime.drive_service,
                )
        finally:
            await self._close_owned_services(runtime)

    async def _upload_with_guard(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        path: Path,
        runtime: UploadRuntimeServices,
        force: bool,
    ) -> bool:
        """Return true only on an explicit account-wide storage refusal."""
        before = status.completed_files
        try:
            await self._upload_path(
                task,
                status,
                path,
                runtime.docx_service,
                runtime.file_uploader,
                runtime.drive_service,
                runtime.import_task_service,
                force=force,
            )
            if status.completed_files > before:
                self._quota.pop(task.account_id, None)
        except RestrictedReferenceError as exc:
            status.skipped_files += 1
            self._record_event(
                status, SyncFileEvent(path=str(path), status="skipped", message=str(exc)), task,
            )
        except IdentityChanged as exc:
            self._record_event(
                status, SyncFileEvent(path=str(path), status="identity_review", message=str(exc)), task,
            )
        except FileNotFoundError:
            try:
                source_absent = not path.exists()
            except OSError:
                source_absent = False
            if not source_absent:
                raise
            status.skipped_files += 1
            self._record_event(
                status,
                SyncFileEvent(
                    path=str(path),
                    status="skipped",
                    message="源文件已移动或删除，取消旧路径上传",
                ),
                None,
            )
            logger.info("源文件已移动或删除，跳过旧路径上传: task_id={} path={}", task.id, path)
        except Exception as exc:
            error_message = describe_exception(exc)
            status.failed_files += 1
            status.last_error = error_message
            self._record_event(
                status,
                SyncFileEvent(
                    path=str(path),
                    status="failed",
                    message=error_message,
                ),
                None,
            )
            logger.error(
                "上传失败: task_id={} path={} error={}",
                task.id,
                path,
                error_message,
            )
            if isinstance(exc, UploadRejected) and exc.code == QUOTA:
                self._quota.setdefault(task.account_id, QuotaDelay()).reject(time.monotonic())
                return True
        return False

    @staticmethod
    async def _close_owned_services(runtime: UploadRuntimeServices) -> None:
        for service in runtime.owned_services:
            close = getattr(service, "close", None)
            if close:
                await close()


__all__ = ["SyncUploadOrchestrationService", "UploadRuntimeServices"]
