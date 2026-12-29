from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from loguru import logger

from src.core.error_text import describe_exception
from src.services.docx_revision import parse_revision, read_revision, stamp_revision
from src.services.bitable_service import BitableService
from src.services.docx_service import DocxService
from src.services.drive_service import DriveNode, DriveService
from src.services.binding_index import BindingIndex
from src.services.projection_guard import DownloadReferences, PartialProjection
from src.services.review_flow import (
    already_reviewed, count_review, has_review_decision, reserve_for_review, review_binding, review_order,
)
from src.services.download_manifest import DownloadManifest
from src.services.export_task_service import ExportTaskService
from src.services.file_downloader import FileDownloader
from src.services.file_uploader import FileUploader
from src.services.path_sanitizer import sanitize_path_segment
from src.services.sheet_service import SheetService
from src.services.sync_download_support_service import (
    DownloadCandidate,
    build_legacy_docx_placeholder_refresh_revision,
)
from src.services.sync_link_service import SyncLinkItem, SyncLinkService, stream_task_links
from src.services.sync_runner_state import SyncFileEvent, SyncTaskStatus
from src.services.sync_runtime import begin_phase, observe_item, advance_item
from src.services.sync_task_service import SyncTaskItem
from src.services.sync_path_mode import path_supports_direction, task_for_path
from src.services.sync_scope import exceeds_upload_limit, in_scope, upload_limit_mib
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import fingerprint, install_download, stage_download, LocalChangeError

FlattenFoldersFn = Callable[[DriveNode], Iterable[Any]]
FlattenFilesFn = Callable[[DriveNode], Iterable[Any]]
MergeSyncedLinkMapFn = Callable[[dict[str, Path], list[SyncLinkItem]], dict[str, Path]]
FolderCloudTokensFn = Callable[[list[Any]], set[str]]
SyncCloudFolderLinksFn = Callable[[SyncTaskItem, list[Any]], Awaitable[None]]
BuildDownloadCandidateFn = Callable[[SyncTaskItem, DriveNode, Path], DownloadCandidate]
HydrateExportSubIdsFn = Callable[..., Awaitable[list[DownloadCandidate]]]
ShouldIgnorePathFn = Callable[[SyncTaskItem, Path], bool]
SelectDownloadCandidatesFn = Callable[[list[DownloadCandidate], dict[str, SyncLinkItem]], tuple[list[DownloadCandidate], list[DownloadCandidate]]]
MatchesDownloadSelectionFn = Callable[..., bool]
BuildCloudFolderPathsFn = Callable[[SyncTaskItem, list[Any]], set[str]]
EnqueueCloudMissingDeletesFn = Callable[..., Awaitable[None]]
RecordEventFn = Callable[[SyncTaskStatus, SyncFileEvent, SyncTaskItem | None], None]
ShouldSkipDownloadForLocalNewerFn = Callable[..., bool]
ShouldSkipDownloadForUnchangedFn = Callable[..., bool]
DownloadDocxFn = Callable[..., Awaitable[str]]
GetLocalSignatureFn = Callable[[Path], tuple[str, int, float] | None]
BuildCloudRevisionFn = Callable[[str, float, str | None], str]
CalculateLocalResourceSignatureFn = Callable[[str, Path], str | None]
RebuildBlockStateFn = Callable[..., Awaitable[None]]
ShouldSyncMdCloudMirrorFn = Callable[[SyncTaskItem], bool]
SyncMarkdownMirrorCopyFn = Callable[..., Awaitable[None]]
SilencePathFn = Callable[[str, Path], None]
ProcessPendingDeletesFn = Callable[..., Awaitable[None]]
WriteMarkdownFn = Callable[[Path, str, float], None]
DownloadExportedFileFn = Callable[..., Awaitable[None]]


@dataclass
class DownloadRuntimeServices:
    drive_service: DriveService
    docx_service: DocxService
    sheet_service: SheetService
    transcoder: DocxTranscoder
    file_downloader: FileDownloader
    file_uploader: FileUploader
    export_task_service: ExportTaskService
    bitable_service: BitableService
    link_service: SyncLinkService
    owned_services: list[Any]


async def close_download_services(runtime: DownloadRuntimeServices) -> None:
    """Close only instances created by this scope and try every closer on error."""
    async with AsyncExitStack() as stack:
        for service in runtime.owned_services:
            close = getattr(service, "close", None)
            if callable(close):
                stack.push_async_callback(close)


class SyncDownloadOrchestrationService:
    def __init__(
        self,
        *,
        add_conflict: Callable[..., Awaitable[object]],
        export_extension_map: dict[str, str],
        flatten_folders: FlattenFoldersFn,
        flatten_files: FlattenFilesFn,
        merge_synced_link_map: MergeSyncedLinkMapFn,
        folder_cloud_tokens: FolderCloudTokensFn,
        sync_cloud_folder_links: SyncCloudFolderLinksFn,
        build_download_candidate: BuildDownloadCandidateFn,
        hydrate_export_sub_ids: HydrateExportSubIdsFn,
        should_ignore_path: ShouldIgnorePathFn,
        select_download_candidates: SelectDownloadCandidatesFn,
        matches_download_selection: MatchesDownloadSelectionFn,
        build_cloud_folder_paths: BuildCloudFolderPathsFn,
        enqueue_cloud_missing_deletes: EnqueueCloudMissingDeletesFn,
        record_event: RecordEventFn,
        should_skip_download_for_local_newer: ShouldSkipDownloadForLocalNewerFn,
        should_skip_download_for_unchanged: ShouldSkipDownloadForUnchangedFn,
        download_docx: DownloadDocxFn,
        download_exported_file: DownloadExportedFileFn,
        get_local_signature: GetLocalSignatureFn,
        build_cloud_revision: BuildCloudRevisionFn,
        calculate_local_resource_signature: CalculateLocalResourceSignatureFn,
        rebuild_block_state: RebuildBlockStateFn,
        should_sync_md_cloud_mirror: ShouldSyncMdCloudMirrorFn,
        sync_markdown_mirror_copy: SyncMarkdownMirrorCopyFn,
        silence_path: SilencePathFn,
        process_pending_deletes: ProcessPendingDeletesFn,
        write_markdown: WriteMarkdownFn,
        skip_cloud_folder: ShouldIgnorePathFn | None = None,
    ) -> None:
        self._add_conflict = add_conflict
        self._export_extension_map = export_extension_map
        self._flatten_folders = flatten_folders
        self._flatten_files = flatten_files
        self._merge_synced_link_map = merge_synced_link_map
        self._folder_cloud_tokens = folder_cloud_tokens
        self._sync_cloud_folder_links = sync_cloud_folder_links
        self._build_download_candidate = build_download_candidate
        self._hydrate_export_sub_ids = hydrate_export_sub_ids
        self._should_ignore_path = should_ignore_path
        self._skip_cloud_folder = skip_cloud_folder or should_ignore_path
        self._select_download_candidates = select_download_candidates
        self._matches_download_selection = matches_download_selection
        self._build_cloud_folder_paths = build_cloud_folder_paths
        self._enqueue_cloud_missing_deletes = enqueue_cloud_missing_deletes
        self._record_event = record_event
        self._should_skip_download_for_local_newer = should_skip_download_for_local_newer
        self._should_skip_download_for_unchanged = should_skip_download_for_unchanged
        self._download_docx = download_docx
        self._download_exported_file = download_exported_file
        self._get_local_signature = get_local_signature
        self._build_cloud_revision = build_cloud_revision
        self._calculate_local_resource_signature = calculate_local_resource_signature
        self._rebuild_block_state = rebuild_block_state
        self._should_sync_md_cloud_mirror = should_sync_md_cloud_mirror
        self._sync_markdown_mirror_copy = sync_markdown_mirror_copy
        self._silence_path = silence_path
        self._process_pending_deletes = process_pending_deletes
        self._write_markdown = write_markdown

    async def run_download(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        runtime: DownloadRuntimeServices,
        allow_deletes: bool = True,
        selected_paths: set[str] | None = None,
        selected_cloud_tokens: set[str] | None = None,
        force_paths: set[str] | None = None,
    ) -> None:
        manifest = None
        try:
            manifest = DownloadManifest(lambda node, folder: self._build_download_candidate(task, node, folder))
            begin_phase("scanning_cloud", direction="download")
            skip_folder = self._skip_cloud_folder if allow_deletes else self._should_ignore_path
            tree = await runtime.drive_service.scan_folder(
                task.cloud_folder_token, name=task.name or "同步根目录", on_file=manifest.on_file,
                skip_folder=lambda parts: skip_folder(
                    task, Path(task.local_path).joinpath(*(sanitize_path_segment(part) for part in parts)),
                ),
            )
            begin_phase("checking", direction="download")
            folders = list(self._flatten_folders(tree))
            await self._sync_cloud_folder_links(task, folders)
            # 老的树形数据源仍可把文件放在 children 中。流式数据源只保留文件夹。
            for node, relative in self._flatten_files(tree):
                manifest.add(node, relative)
            del tree
            logger.debug("下载阶段: task_id={} folders={} files={}", task.id, len(folders), manifest.count)
            known_cloud_tokens = self._folder_cloud_tokens(folders)
            selected_cloud_paths = self._build_cloud_folder_paths(task, folders)
            del folders
            persisted_links = [item async for item in stream_task_links(runtime.link_service, task.id)]
            persisted_by_path = {item.local_path: item for item in persisted_links}
            manifest.plan_markdown(persisted_links)
            known_bindings = BindingIndex(persisted_links)
            seen_tokens: set[str] = set()
            link_map: dict[str, Path] = {}
            reachable: set[Path] = set()

            def choose(first: DownloadCandidate, second: DownloadCandidate) -> DownloadCandidate:
                winners, _ = self._select_download_candidates([first, second], persisted_by_path)
                return winners[0]

            blocked_count = 0
            for batch in manifest.batches():
                indexed = []
                for seq, node, folder in batch:
                    candidate = self._build_download_candidate(task, node, folder)
                    known_cloud_tokens.add(candidate.effective_token)
                    seen_tokens.add(candidate.effective_token)
                    if not self._should_ignore_path(task, candidate.target_path):
                        indexed.append((seq, candidate))
                enriched = await self._hydrate_export_sub_ids(
                    [item for _, item in indexed], runtime.drive_service,
                    sheet_service=runtime.sheet_service, bitable_service=runtime.bitable_service,
                )
                for (seq, _), item in zip(indexed, enriched, strict=True):
                    natural = item.target_path
                    item=manifest.assign(seq,item)
                    if already_reviewed(item.target_path):
                        continue
                    if seq in manifest.blocked or not known_bindings.accepts(
                        item.effective_token, item.target_path, item.effective_type,
                        item.node.parent_token, bool(item.node.shortcut_info or item.node.via_shortcut),
                    ):
                        previous = set(known_bindings.groups.get(item.effective_token, {}))
                        visible = {
                            path for path in previous
                            if not self._should_ignore_path(task, path)
                            and (not selected_paths or str(path) in selected_paths)
                        }
                        if item.effective_token in manifest.ambiguous or seq not in manifest.blocked:
                            reserve_for_review(item.target_path, item.effective_token)
                            for path in previous:
                                reserve_for_review(path)
                        # A bidirectional scan can be the first and only authority
                        # to block an upload-only binding. Report the old path
                        # even when the new location cannot be downloaded.
                        selected = not selected_cloud_tokens or item.effective_token in selected_cloud_tokens
                        applicable = any(
                            path_supports_direction(task, p, "upload")
                            or path_supports_direction(task, p, "download")
                            for p in visible
                        )
                        if selected and (
                            applicable or (
                                (not selected_paths or str(item.target_path) in selected_paths)
                                and path_supports_direction(task, natural, "download")
                            )
                        ):
                            reported = next(iter(visible)) if len(visible) == 1 else natural
                            blocked_count += 1
                            self._record_event(status, SyncFileEvent(
                                path=str(reported), status="identity_review",
                                message="云端对象的路径、类型或快捷方式不能唯一确认，已保留原映射",
                            ), None)
                        continue
                    if self._should_ignore_path(task,item.target_path):
                        continue
                    link_map[item.effective_token]=item.target_path
                    known_cloud_tokens.add(item.effective_token)
                    selected_cloud_paths.add(str(item.target_path))
                    included = (path_supports_direction(task, natural, "download")
                                and path_supports_direction(task, item.target_path, "download"))
                    if included and (selected_paths or selected_cloud_tokens):
                        included = self._matches_download_selection(
                            item, selected_paths=selected_paths,
                            selected_cloud_tokens=selected_cloud_tokens,
                        )
                    manifest.consider(seq, item, included, choose)
                    if included and (current := persisted_by_path.get(str(item.target_path))):
                        if current.review_pending and current.cloud_token == item.effective_token:
                            reachable.add(item.target_path)
                await asyncio.sleep(0)
            # A rejected or ignored live path cannot be reintroduced as a stale
            # reference. Only absent, unambiguous legacy links can fill gaps.
            link_map = self._merge_synced_link_map(
                link_map, [
                    link for link in persisted_links
                    if link.cloud_token not in seen_tokens and in_scope(task, Path(link.local_path))
                ],
            )
            del known_bindings, seen_tokens
            if allow_deletes and not (selected_paths or selected_cloud_tokens):
                await self._note_unreachable_reviews(
                    task, status, runtime.link_service, persisted_links, reachable
                )
            if allow_deletes:
                await self._enqueue_cloud_missing_deletes(
                    task=task,
                    status=status,
                    persisted_links=persisted_links,
                    cloud_paths=selected_cloud_paths,
                    known_cloud_tokens=known_cloud_tokens,
                )
            del persisted_links, selected_cloud_paths
            status.total_files += manifest.total + blocked_count
            begin_phase("downloading", direction="download", total=manifest.total + blocked_count)

            for duplicated in manifest.candidates(duplicates=True):
                observe_item(str(duplicated.target_path))
                status.skipped_files += 1
                self._record_event(
                    status,
                    SyncFileEvent(
                        path=str(duplicated.target_path),
                        status="skipped",
                        message=(
                            "云端存在同名文件，已跳过重复项: "
                            f"type={duplicated.effective_type} token={duplicated.effective_token}"
                        ),
                    ),
                    None,
                )
                logger.info(
                    "跳过重复同名云端文件: task_id={} path={} type={} token={}",
                    task.id,
                    duplicated.target_path,
                    duplicated.effective_type,
                    duplicated.effective_token,
                )
                advance_item()

            def work_items():
                pending = []
                for candidate in manifest.candidates():
                    link = persisted_by_path.get(str(candidate.target_path))
                    if status.trigger_source in {"scheduled_upload", "scheduled_download"} and link and link.review_pending:
                        pending.append((link, candidate))
                    else:
                        yield candidate
                for _, candidate in sorted(pending, key=lambda item: review_order(item[0])):
                    yield candidate

            for candidate in work_items():
                observe_item(str(candidate.target_path))
                await self._download_candidate(
                    task=task,
                    status=status,
                    candidate=candidate,
                    runtime=runtime,
                    persisted=persisted_by_path.get(str(candidate.target_path)),
                    link_map=link_map,
                    force_paths=force_paths,
                    allow_cloud_writes=allow_deletes,
                )
                advance_item()

            if allow_deletes:
                begin_phase("deleting", direction="download")
                await self._process_pending_deletes(
                    task=task,
                    status=status,
                    drive_service=runtime.drive_service,
                    known_cloud_tokens=known_cloud_tokens,
                )
        finally:
            if manifest is not None:
                manifest.close()
            await close_download_services(runtime)

    async def _note_unreachable_reviews(
        self,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        links: SyncLinkService,
        items: list[SyncLinkItem],
        reachable: set[Path],
    ) -> None:
        """A surviving token on a different path cannot verify an old document."""
        from src.services.markdown_identity import direction_allowed

        for link in items:
            if not link.review_pending:
                continue
            path = Path(link.local_path)
            if (path in reachable or has_review_decision(path) or self._should_ignore_path(task, path)
                    or not direction_allowed(task, link, "download")):
                continue
            reported = already_reviewed(path)
            reserve_for_review(path)
            # A negative observation is only a retry hint. The first valid live
            # timestamp will bypass the delay if this direct path returns.
            repeated = link.review_result == "identity_review" and link.review_seen_mtime == -1
            if not repeated and hasattr(links, "record_review_attempt"):
                await links.record_review_attempt(link, "identity_review", -1)
            if not reported:
                status.total_files += 1
                if repeated:
                    status.review_files += 1
                    status.protected_files += 1
                else:
                    self._record_event(status, SyncFileEvent(
                        path=str(path), status="identity_review",
                        message="云端清单中无法确认旧路径，保留文件和映射，未联动删除",
                    ), task)

    async def _download_candidate(
        self,
        *,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        candidate: DownloadCandidate,
        runtime: DownloadRuntimeServices,
        persisted: SyncLinkItem | None,
        link_map: dict[str, Path],
        force_paths: set[str] | None,
        allow_cloud_writes: bool,
    ) -> None:
        if already_reviewed(candidate.target_path, candidate.effective_token):
            return
        if persisted and persisted.protected_binding:
            status.skipped_files += 1
            return
        if not path_supports_direction(task, candidate.target_path, "download"):
            return
        original_task = task
        task = task_for_path(task, candidate.target_path)
        node = candidate.node
        effective_token = candidate.effective_token
        effective_type = candidate.effective_type
        target_path = candidate.target_path
        mtime = candidate.mtime
        forced = bool(force_paths and str(target_path) in force_paths)
        if not persisted and (not forced) and self._should_skip_download_for_local_newer(
            task=task,
            local_path=target_path,
            cloud_mtime=mtime,
        ):
            status.skipped_files += 1
            self._record_event(
                status,
                SyncFileEvent(
                    path=str(target_path),
                    status="skipped",
                    message="本地较新，跳过下载",
                ),
                None,
            )
            logger.info(
                "检测到本地较新文件，跳过下载: task_id={} path={} cloud_mtime={} local_mtime={}",
                task.id,
                target_path,
                mtime,
                target_path.stat().st_mtime,
            )
            return
        check_server = bool(persisted and persisted.cloud_mtime != mtime and (
            (effective_type in {"docx","doc"} and parse_revision(persisted.cloud_revision)) or
            (effective_type=="file" and persisted.cloud_mtime is not None and
             (persisted.cloud_mtime<=0 or persisted.cloud_mtime>mtime))
        ))
        if (not forced) and not check_server and not (persisted and persisted.review_pending) and self._should_skip_download_for_unchanged(
            local_path=target_path,
            cloud_mtime=mtime,
            persisted=persisted,
            effective_token=effective_token,
            effective_type=effective_type,
        ):
            status.skipped_files += 1
            self._record_event(
                status,
                SyncFileEvent(
                    path=str(target_path),
                    status="skipped",
                    message="云端未更新，跳过下载",
                ),
                None,
            )
            logger.info(
                "云端未更新，跳过下载: task_id={} path={} type={} token={} cloud_mtime={}",
                task.id,
                target_path,
                effective_type,
                effective_token,
                mtime,
            )
            return

        try:
            if not target_path.resolve().is_relative_to(Path(task.local_path).resolve()):
                raise LocalChangeError("下载目标超出本地同步目录")
            if persisted and (persisted.cloud_token != effective_token or persisted.cloud_type != effective_type):
                raise LocalChangeError("相同路径对应不同的云端文件，等待核对")
            # The upload cap is not a download cap. A new remote file or one
            # matching the previous local baseline may still be downloaded.
            # Never use a forced conflict choice to discard a suppressed edit.
            baseline = persisted.local_hash if persisted else None
            over_limit = exceeds_upload_limit(task, target_path)
            before = None
            if (over_limit and baseline) or (not over_limit and not (persisted and persisted.review_pending)):
                before = await asyncio.to_thread(fingerprint, target_path)
            if ((over_limit or exceeds_upload_limit(task, target_path))
                    and (not baseline or before != baseline or (persisted and persisted.publication_pending))):
                status.skipped_files += 1
                self._record_event(status, SyncFileEvent(
                    path=str(target_path), status="skipped",
                    message=(f"本地文件超过上传上限 {upload_limit_mib(task)} MiB 且内容未经确认，"
                             "保留本地文件，跳过下载覆盖"),
                ), original_task)
                return
            if persisted and persisted.review_pending:
                event = await review_binding(
                    original_task, persisted, runtime.link_service, runtime.drive_service,
                    runtime.docx_service, runtime.transcoder, references=link_map,
                    expected_member=(candidate.node.name, candidate.node.modified_time),
                )
                count_review(status, event)
                self._record_event(status, event, original_task)
                return
            explicit = forced and status.trigger_source == "conflict_resolution"
            live_revision = None
            expected_revision = parse_revision(persisted.cloud_revision) if persisted else None
            if persisted and before and baseline and not explicit and (
                check_server or (effective_type in {"doc","docx"} and parse_revision(persisted.cloud_revision))
            ):
                same=False
                if effective_type in {"doc","docx"} and expected_revision:
                    live_revision=await read_revision(runtime.docx_service,effective_token)
                    if not live_revision:
                        raise LocalChangeError("无法确认云文档修订号，保留原文")
                    if live_revision < expected_revision:
                        raise PartialProjection("云文档修订号早于已核对版本")
                    same=live_revision==expected_revision
                elif effective_type=="file" and hasattr(runtime.file_downloader,"matches_file"):
                    same=await runtime.file_downloader.matches_file(
                        effective_token,expected_hash=baseline,expected_size=persisted.local_size)
                if same:
                    # Time can change independently of the bytes or Docx revision.
                    # Never replace the source with the projection of our own upload.
                    await runtime.link_service.upsert_link(
                        local_path=str(target_path),task_id=task.id,cloud_token=effective_token,
                        cloud_type=effective_type,cloud_parent_token=node.parent_token,
                        cloud_name=node.name,cloud_mtime=mtime,cloud_revision=persisted.cloud_revision,
                        local_hash=baseline,local_size=persisted.local_size,local_mtime=persisted.local_mtime,
                    )
                    status.skipped_files+=1
                    self._record_event(status,SyncFileEvent(path=str(target_path),status="skipped",
                                        message="云端版本已确认，保留本地原文"),None)
                    return
            publishing = bool(persisted and persisted.publication_pending)
            if publishing and not before:
                raise PartialProjection("待发布的本地文件当前不可用")
            if before and baseline and (before != baseline or publishing) and not explicit:
                cloud_base = persisted.cloud_mtime if persisted.cloud_mtime is not None else persisted.updated_at
                if mtime > cloud_base or task.sync_mode == "download_only" or forced or publishing:
                    await self._add_conflict(
                        local_path=str(target_path), cloud_token=effective_token, local_hash=before,
                        db_hash=baseline, cloud_version=int(mtime * 1000), db_version=int(cloud_base * 1000),
                    )
                    event = SyncFileEvent(path=str(target_path), status="conflict", message="已保留本地修改，请核对云端版本")
                else:
                    event = SyncFileEvent(path=str(target_path), status="skipped", message="待上传本地修改")
                status.skipped_files += 1
                self._record_event(status, event, None)
                return
            guard = dict(before=before, baseline=baseline, use_remote=explicit)
            if effective_type in {"docx", "doc"}:
                from src.services.sync_path_mode import resource_scope
                with resource_scope(original_task):
                    await self._download_document_candidate(
                        task=task,
                        guard=guard,
                        status=status,
                        candidate=candidate,
                        runtime=runtime,
                        link_map=link_map,
                        allow_cloud_writes=allow_cloud_writes,
                        expected_revision=expected_revision,
                        observed_revision=live_revision,
                    )
                return
            if effective_type in self._export_extension_map:
                await self._download_export_candidate(
                    task=task,
                    guard=guard,
                    status=status,
                    candidate=candidate,
                    runtime=runtime,
                )
                return
            if effective_type == "file":
                await self._download_file_candidate(
                    task=task,
                    guard=guard,
                    status=status,
                    candidate=candidate,
                    runtime=runtime,
                )
                return
            status.skipped_files += 1
            self._record_event(
                status,
                SyncFileEvent(
                    path=str(target_path),
                    status="skipped",
                    message=f"暂不支持类型: {effective_type}",
                ),
                None,
            )
        except PartialProjection as exc:
            self._record_event(status, SyncFileEvent(
                path=str(target_path), status="identity_review",
                message=f"云文档未通过完整性核对，已保留原件和映射。{exc}",
            ), original_task)
        except Exception as exc:
            error_message = describe_exception(exc)
            status.failed_files += 1
            status.last_error = error_message
            self._record_event(
                status,
                SyncFileEvent(
                    path=str(target_path),
                    status="failed",
                    message=(
                        f"type={effective_type} token={effective_token} "
                        f"error={error_message}"
                    ),
                ),
                None,
            )
            logger.error(
                "下载失败: task_id={} path={} type={} token={} error={}",
                task.id,
                target_path,
                effective_type,
                effective_token,
                error_message,
            )

    async def _download_document_candidate(
        self,
        *,
        guard: dict,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        candidate: DownloadCandidate,
        runtime: DownloadRuntimeServices,
        link_map: dict[str, Path],
        allow_cloud_writes: bool,
        expected_revision: int | None = None,
        observed_revision: int | None = None,
    ) -> None:
        node = candidate.node
        effective_token = candidate.effective_token
        target_dir = candidate.target_dir
        target_path = candidate.target_path
        mtime = candidate.mtime
        revision = await read_revision(runtime.docx_service, effective_token)
        if expected_revision and (type(revision) is not int or revision < expected_revision):
            raise PartialProjection("云文档修订号缺失或早于已核对版本")
        if observed_revision is not None and revision != observed_revision:
            raise PartialProjection("核对与读取之间云文档版本发生变化")
        markdown = await self._download_docx(
            effective_token,
            docx_service=runtime.docx_service,
            transcoder=runtime.transcoder,
            base_dir=target_dir,
            link_map=DownloadReferences(task, runtime.link_service, runtime.drive_service, link_map),
        )
        if not markdown.strip():
            raise PartialProjection("下载结果缺少正文")
        if revision and revision != await read_revision(runtime.docx_service, effective_token):
            raise PartialProjection("读取期间云文档版本变化，请重新下载")
        self._silence_path(task.id, target_path)
        with stage_download(target_path) as stage:
            self._silence_path(task.id, stage)
            self._write_markdown(stage, markdown, mtime)
            signature = install_download(task.id, target_path, stage, **guard)
        cloud_revision = stamp_revision(self._build_cloud_revision(effective_token, mtime), revision)
        resource_signature = self._calculate_local_resource_signature(markdown, target_dir)
        await runtime.link_service.upsert_link(
            local_path=str(target_path),
            cloud_token=effective_token,
            cloud_type=candidate.effective_type,
            task_id=task.id,
            updated_at=mtime,
            cloud_parent_token=node.parent_token,
            cloud_name=node.name,
            via_shortcut=bool(getattr(node,"shortcut_info",None) or getattr(node,"via_shortcut",False)),
            local_hash=signature[0] if signature else None,
            local_size=signature[1] if signature else None,
            local_mtime=signature[2] if signature else None,
            cloud_revision=cloud_revision,
            cloud_mtime=mtime,
            local_resource_signature=resource_signature,
            resource_sync_revision=cloud_revision,
            placeholder_refresh_revision=(
                build_legacy_docx_placeholder_refresh_revision(effective_token, mtime)
            ),
        )
        if task.sync_mode in {"bidirectional", "upload_only"} and ((task.update_mode or "auto") != "full"):
            await self._rebuild_block_state(
                task=task,
                docx_service=runtime.docx_service,
                document_id=effective_token,
                markdown=markdown,
                base_path=target_dir.as_posix(),
                file_path=target_path,
                user_id_type="open_id",
            )
        # A Docx projection is never evidence of the original Markdown bytes.
        self._silence_path(task.id, target_path)
        status.completed_files += 1
        self._record_event(
            status,
            SyncFileEvent(path=str(target_path), status="downloaded"),
            None,
        )

    async def _download_export_candidate(
        self,
        *,
        guard: dict,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        candidate: DownloadCandidate,
        runtime: DownloadRuntimeServices,
    ) -> None:
        node = candidate.node
        effective_token = candidate.effective_token
        target_path = candidate.target_path
        mtime = candidate.mtime
        export_extension = self._export_extension_map[candidate.effective_type]
        self._silence_path(task.id, target_path)
        with stage_download(target_path) as stage:
            self._silence_path(task.id, stage)
            await self._download_exported_file(
                export_task_service=runtime.export_task_service,
                file_downloader=runtime.file_downloader,
                file_token=effective_token,
                file_type=candidate.effective_type,
                target_path=stage,
                mtime=mtime,
                export_extension=export_extension,
                export_sub_id=candidate.export_sub_id,
            )
            signature = install_download(task.id, target_path, stage, **guard)
        await runtime.link_service.upsert_link(
            local_path=str(target_path),
            cloud_token=effective_token,
            cloud_type=candidate.effective_type,
            task_id=task.id,
            updated_at=mtime,
            cloud_parent_token=node.parent_token,
            cloud_name=node.name,
            via_shortcut=bool(getattr(node,"shortcut_info",None) or getattr(node,"via_shortcut",False)),
            local_hash=signature[0] if signature else None,
            local_size=signature[1] if signature else None,
            local_mtime=signature[2] if signature else None,
            cloud_revision=self._build_cloud_revision(effective_token, mtime),
            cloud_mtime=mtime,
        )
        self._silence_path(task.id, target_path)
        status.completed_files += 1
        self._record_event(
            status,
            SyncFileEvent(path=str(target_path), status="downloaded"),
            None,
        )

    async def _download_file_candidate(
        self,
        *,
        guard: dict,
        task: SyncTaskItem,
        status: SyncTaskStatus,
        candidate: DownloadCandidate,
        runtime: DownloadRuntimeServices,
    ) -> None:
        node = candidate.node
        effective_token = candidate.effective_token
        target_path = candidate.target_path
        mtime = candidate.mtime
        self._silence_path(task.id, target_path)
        with stage_download(target_path) as stage:
            self._silence_path(task.id, stage)
            await runtime.file_downloader.download(
                file_token=effective_token, file_name=stage.name, target_dir=stage.parent, mtime=mtime,
            )
            signature = install_download(task.id, target_path, stage, **guard)
        await runtime.link_service.upsert_link(
            local_path=str(target_path),
            cloud_token=effective_token,
            cloud_type=candidate.effective_type,
            task_id=task.id,
            updated_at=mtime,
            cloud_parent_token=node.parent_token,
            cloud_name=node.name,
            via_shortcut=bool(getattr(node,"shortcut_info",None) or getattr(node,"via_shortcut",False)),
            local_hash=signature[0] if signature else None,
            local_size=signature[1] if signature else None,
            local_mtime=signature[2] if signature else None,
            cloud_revision=self._build_cloud_revision(effective_token, mtime),
            cloud_mtime=mtime,
        )
        self._silence_path(task.id, target_path)
        status.completed_files += 1
        self._record_event(
            status,
            SyncFileEvent(path=str(target_path), status="downloaded"),
            None,
        )


__all__ = ["DownloadRuntimeServices", "SyncDownloadOrchestrationService", "close_download_services"]
