from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger

from src.services.docx_service import (
    DocxService,
    has_markdown_table_exceeding_create_limit,
)
from src.services.drive_service import DriveService
from src.services.docx_revision import parse_revision, write_session, stamp_revision
from src.services.docx_references import ReferencePlan
from src.services.transfer_guard import CreationGuard, keep_version, source_for, signature
from src.services.file_uploader import FileUploader
from src.services.import_task_service import ImportTaskService
from src.services.markdown_identity import direction_allowed
from src.services.sync_link_service import SyncLinkItem, SyncLinkService
from src.services.sync_runner_state import SyncFileEvent, SyncTaskStatus
from src.services.sync_task_service import SyncTaskItem
from src.services.sync_path_mode import source_task
from src.services.sync_scope import exceeds_upload_limit, in_scope, upload_limit_mib
from src.services.sync_scope_preview import iter_local_targets
from src.services.review_flow import already_reviewed, count_review, review_binding
from src.services.transcoder import DocxTranscoder

UploadFileFn = Callable[..., Awaitable[None]]
CreateCloudDocForMarkdownFn = Callable[..., Awaitable[tuple[SyncLinkItem | None, bool]]]
BlockMarkdownUploadGuardFn = Callable[..., Awaitable[bool]]
ListBlockStatesFn = Callable[[str, str], Awaitable[list]]
HasUploadableMarkdownImagesFn = Callable[[str, str | Path | None], bool]
CalculateLocalResourceSignatureFn = Callable[[str, str | Path | None], str | None]
IsLocalResourceStateSyncedFn = Callable[..., bool]
IsMarkdownTableRenderStateSyncedFn = Callable[..., bool]
BootstrapBlockStateFn = Callable[..., Awaitable[None]]
ApplyBlockUpdateFn = Callable[..., Awaitable[bool]]
RebuildBlockStateFn = Callable[..., Awaitable[None]]
BuildCloudRevisionFn = Callable[..., str | None]
ResolveCloudParentFn = Callable[..., Awaitable[str]]
ShouldSyncMdCloudMirrorFn = Callable[[SyncTaskItem], bool]
SyncMarkdownMirrorCopyFn = Callable[..., Awaitable[None]]
HasLocalImageRevisionFn = Callable[[str | None], bool]
HasMarkdownTableRenderRevisionFn = Callable[[str | None], bool]
RecordEventFn = Callable[[SyncTaskStatus, SyncFileEvent, SyncTaskItem | None], None]


class RestrictedReferenceError(RuntimeError):
    """An explicit caller must not mistake a policy rejection for a published document."""


def restricted_references(task: SyncTaskItem, path: Path, markdown: str) -> list[Path]:
    """Inspect task-local dependencies once per target, preserving the source verbatim."""
    root = Path(task.local_path)
    ignored = [root / part for part in task.ignored_subpaths if part]
    blocked = []
    for target in dict.fromkeys(iter_local_targets(path, markdown)):
        if not target.is_relative_to(root):
            # A native note can contain links to other workspaces. Never open
            # those files. Online conversion performs its own ownership checks.
            continue
        if target.is_dir():
            continue
        if (not in_scope(task, target) or any(target.is_relative_to(folder) for folder in ignored)
                or exceeds_upload_limit(task, target)):
            blocked.append(target)
    return blocked


def _blocked_dependencies(task: SyncTaskItem, path: Path, source: Path) -> list[Path]:
    # The snapshot is also sent as-is for native Markdown, including non-UTF8
    # content. Decoding for dependency inspection must never rewrite its bytes.
    with source.open("rb") as stream:
        prefix = stream.read(2)
    encoding = "utf-16" if prefix in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    text = source.read_text(encoding=encoding, errors="replace")
    if "[" not in text and "<" not in text:
        return []
    return restricted_references(task, path, text)


class SyncMarkdownUploadService:
    def __init__(
        self,
        *,
        link_service: SyncLinkService,
        doc_locks: dict[str, asyncio.Lock],
        upload_file: UploadFileFn,
        create_cloud_doc_for_markdown: CreateCloudDocForMarkdownFn,
        block_markdown_upload_when_cloud_changed: BlockMarkdownUploadGuardFn,
        list_block_states: ListBlockStatesFn,
        has_uploadable_markdown_images: HasUploadableMarkdownImagesFn,
        calculate_local_resource_signature: CalculateLocalResourceSignatureFn,
        is_local_resource_state_synced: IsLocalResourceStateSyncedFn,
        is_markdown_table_render_state_synced: IsMarkdownTableRenderStateSyncedFn,
        bootstrap_block_state: BootstrapBlockStateFn,
        apply_block_update: ApplyBlockUpdateFn,
        rebuild_block_state: RebuildBlockStateFn,
        build_cloud_revision: BuildCloudRevisionFn,
        resolve_cloud_parent: ResolveCloudParentFn,
        should_sync_md_cloud_mirror: ShouldSyncMdCloudMirrorFn,
        sync_markdown_mirror_copy: SyncMarkdownMirrorCopyFn,
        has_local_image_revision: HasLocalImageRevisionFn,
        has_markdown_table_render_revision: HasMarkdownTableRenderRevisionFn,
        record_event: RecordEventFn,
        review_projector: DocxTranscoder | None = None,
    ) -> None:
        self._review_projector = review_projector
        self._link_service = link_service
        self._doc_locks = doc_locks
        self._upload_file = upload_file
        self._create_cloud_doc_for_markdown = create_cloud_doc_for_markdown
        self._block_markdown_upload_when_cloud_changed = (
            block_markdown_upload_when_cloud_changed
        )
        self._list_block_states = list_block_states
        self._has_uploadable_markdown_images = has_uploadable_markdown_images
        self._calculate_local_resource_signature = (
            calculate_local_resource_signature
        )
        self._is_local_resource_state_synced = is_local_resource_state_synced
        self._is_markdown_table_render_state_synced = (
            is_markdown_table_render_state_synced
        )
        self._bootstrap_block_state = bootstrap_block_state
        self._apply_block_update = apply_block_update
        self._rebuild_block_state = rebuild_block_state
        self._build_cloud_revision = build_cloud_revision
        self._resolve_cloud_parent = resolve_cloud_parent
        self._should_sync_md_cloud_mirror = should_sync_md_cloud_mirror
        self._sync_markdown_mirror_copy = sync_markdown_mirror_copy
        self._has_local_image_revision = has_local_image_revision
        self._has_markdown_table_render_revision = (
            has_markdown_table_render_revision
        )
        self._record_event = record_event

    async def upload_markdown(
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
        create_document: bool = False,
    ) -> None:
        link = await self._link_service.get_by_local_path(str(path))
        if link and link.task_id != task.id:
            raise RuntimeError("此路径属于其他任务，未覆盖")
        if link and link.protected_binding:
            if link.pair_role == "retained" and signature(source_for(path))[0] != link.local_hash:
                raise RuntimeError("保留原件存在本地修改，已保留双方内容，请核对协作关系")
            status.skipped_files += 1
            self._record_event(status, SyncFileEvent(
                path=str(path), status="skipped", message="协作版本处于保护状态，跳过自动上传"
            ), task)
            return
        if already_reviewed(path, link.cloud_token if link else None):
            return
        # Do this before legacy review, native upload, document creation or
        # mirror writes. An attachment excluded by policy is never implicit.
        original = source_task(task)
        blocked = await asyncio.to_thread(_blocked_dependencies, original, path, source_for(path))
        if blocked:
            raise RestrictedReferenceError(
                f"有 {len(blocked)} 个引用目标不在同步范围、已忽略或超过上传上限 "
                f"{upload_limit_mib(original)} MiB，已保留原文档。请在同步范围预览中核对引用"
            )
        if link and link.review_pending:
            if not direction_allowed(task, link, "upload"):
                status.skipped_files += 1
                self._record_event(status, SyncFileEvent(
                    path=str(path), status="skipped", message="历史原始路径受同步规则保护，已跳过核对",
                ), original)
                return
            event = await review_binding(
                source_task(task), link, self._link_service, drive_service, docx_service,
                self._review_projector,
            )
            count_review(status, event)
            self._record_event(status, event, task)
            return
        if link and link.cloud_type not in {"doc","docx","file"}:
            raise RuntimeError("已绑定的云端类型与 Markdown 不兼容")
        if link:
            if not direction_allowed(task,link,"upload"):
                raise RuntimeError("原始名称或当前路径不允许上传")
        # A filename extension never authorizes creation of an online document.
        # Historical mirror settings only apply to already bound online documents.
        if (link and link.cloud_type == "file") or (not link and not create_document):
            await self._upload_file(
                task,
                status,
                path,
                file_uploader,
                drive_service,
                force=force,
            )
            return

        imported_doc = False
        references = None
        guard = CreationGuard(task.id, path, "docx")
        if not link:
            digest, size, _ = signature(source_for(path))
            if not size:
                raise RuntimeError("不能将空白原件转换为云文档")
            references = await ReferencePlan.prepare(
                source_for(path).read_text(encoding="utf-8"), path.parent, task, self._link_service, drive_service,
            )
            await asyncio.to_thread(keep_version, task.id, path, source_for(path), digest)
            link, imported_doc = await self._create_cloud_doc_for_markdown(
                task=task,
                status=status,
                path=path,
                file_uploader=file_uploader,
                drive_service=drive_service,
                import_task_service=import_task_service,
            )
            if not link:
                status.failed_files += 1
                self._record_event(
                    status,
                    SyncFileEvent(
                        path=str(path),
                        status="failed",
                        message="创建云端文档失败",
                    ),
                    task,
                )
                return

        source = source_for(path)
        markdown = source.read_text(encoding="utf-8")
        base_path = path.parent.as_posix()
        file_hash, file_size, mtime = signature(source)
        has_uploadable_images = self._has_uploadable_markdown_images(markdown, base_path)
        resource_signature = self._calculate_local_resource_signature(
            markdown,
            base_path,
        )
        update_mode = task.update_mode or "auto"
        has_large_table_over_limit = has_markdown_table_exceeding_create_limit(
            markdown,
            max_rows=8,
        )
        table_render_repair_required = (
            has_large_table_over_limit and update_mode != "partial"
        )

        if not imported_doc and await self._block_markdown_upload_when_cloud_changed(
            task=task,
            status=status,
            path=path,
            link=link,
            file_hash=file_hash,
            markdown=markdown,
            drive_service=drive_service,
            docx_service=docx_service,
            force=force,
        ):
            return

        explicit = force and status.trigger_source == "conflict_resolution"
        if (not imported_doc and not explicit and callable(getattr(docx_service, "read_revision", None))
                and parse_revision(link.cloud_revision) is None):
            raise RuntimeError("历史映射尚未验证云文档版本，未授权覆盖，请先核对双方内容")
        if (not imported_doc and not explicit and parse_revision(link.cloud_revision)
                and link.resource_sync_revision==link.cloud_revision and link.local_hash==file_hash
                and link.local_resource_signature==resource_signature):
            status.skipped_files+=1
            self._record_event(status,SyncFileEvent(path=str(path),status="skipped",
                message="修订、原文和引用均已核对，无需重新转换"),task)
            return
        local_images_repaired = self._has_local_image_revision(link.cloud_revision)
        table_render_repaired = self._has_markdown_table_render_revision(
            link.cloud_revision
        )
        block_states = await self._list_block_states(str(path), link.cloud_token)
        if block_states:
            if link.local_hash == file_hash and all(item.file_hash == file_hash for item in block_states) and (
                self._is_local_resource_state_synced(
                    link=link,
                    resource_signature=resource_signature,
                    has_uploadable_images=has_uploadable_images,
                    local_images_repaired=local_images_repaired,
                )
                and self._is_markdown_table_render_state_synced(
                    repair_required=table_render_repair_required,
                    repaired=table_render_repaired,
                )
            ):
                status.skipped_files += 1
                self._record_event(
                    status,
                    SyncFileEvent(path=str(path), status="skipped", message="内容未变化"),
                    task,
                )
                return
        else:
            if (
                (not imported_doc)
                and link.local_hash
                and link.local_hash == file_hash
                and self._is_local_resource_state_synced(
                    link=link,
                    resource_signature=resource_signature,
                    has_uploadable_images=has_uploadable_images,
                    local_images_repaired=local_images_repaired,
                )
                and self._is_markdown_table_render_state_synced(
                    repair_required=table_render_repair_required,
                    repaired=table_render_repaired,
                )
            ):
                status.skipped_files += 1
                self._record_event(
                    status,
                    SyncFileEvent(path=str(path), status="skipped", message="内容未变化"),
                    task,
                )
                return

        if link.cloud_type not in {"docx", "doc"}:
            status.failed_files += 1
            self._record_event(
                status,
                SyncFileEvent(
                    path=str(path),
                    status="failed",
                    message=f"云端类型不支持 Markdown 覆盖: {link.cloud_type}",
                ),
                task,
            )
            return

        if references is None:
            references = await ReferencePlan.prepare(markdown, path.parent, task, self._link_service, drive_service)
        # Preserve the exact source before any lossy conversion or destructive mutation.
        await asyncio.to_thread(keep_version, task.id, path, source, file_hash)
        if not link.pair_role and self._should_sync_md_cloud_mirror(task):
            await self._sync_markdown_mirror_copy(
                task=task, status=status, path=path,
                file_uploader=file_uploader, drive_service=drive_service,
            )
        if (
            (not imported_doc)
            and (not block_states)
            and update_mode in {"auto", "partial"}
        ):
            await self._bootstrap_block_state(
                path=path,
                cloud_token=link.cloud_token,
                docx_service=docx_service,
                status=status,
            )

        lock = self._doc_locks.setdefault(link.cloud_token, asyncio.Lock())
        markdown_tables_rendered = False
        baseline = None if force and status.trigger_source == "conflict_resolution" else link.cloud_revision
        async with lock, write_session(
            docx_service, link.cloud_token, baseline, task=task, references=references,
        ) as document:
            initial_revision=document.revision
            logger.info(
                "上传文档: task_id={} path={} token={}",
                task.id,
                path,
                link.cloud_token,
            )
            if imported_doc:
                if references.originals or resource_signature or has_uploadable_images or table_render_repair_required:
                    logger.info(
                        "导入创建后检测到需转换器修复的 Markdown 内容，改用块级覆盖: task_id={} path={} token={} has_images={} large_table={}",
                        task.id,
                        path,
                        link.cloud_token,
                        has_uploadable_images,
                        has_large_table_over_limit,
                    )
                    await docx_service.replace_document_content(
                        link.cloud_token,
                        markdown,
                        base_path=base_path,
                        update_mode="full",
                    )
                    markdown_tables_rendered = table_render_repair_required
                await self._rebuild_block_state(
                    task=task,
                    docx_service=docx_service,
                    document_id=link.cloud_token,
                    markdown=markdown,
                    base_path=base_path,
                    file_path=path,
                    user_id_type="open_id",
                )
            else:
                applied = False
                changed_resources = bool(resource_signature and resource_signature != link.local_resource_signature)
                if changed_resources and update_mode == "partial":
                    raise RuntimeError("附件变化需要完整转换，局部更新未确认")
                force_full_replace = (table_render_repair_required or changed_resources) and update_mode == "auto"
                if force_full_replace:
                    logger.info(
                        "检测到大表格或资源变化，完整更新原文档: task_id={} path={} token={} update_mode={}",
                        task.id,
                        path,
                        link.cloud_token,
                        update_mode,
                    )
                if update_mode in {"auto", "partial"} and not force_full_replace:
                    applied = await self._apply_block_update(
                        task=task,
                        docx_service=docx_service,
                        document_id=link.cloud_token,
                        markdown=markdown,
                        base_path=base_path,
                        file_path=path,
                        status=status,
                        force=update_mode == "partial",
                    )
                if not applied:
                    if update_mode == "partial":
                        raise RuntimeError("partial 模式要求块级更新，但未产生可应用差异")
                    await docx_service.replace_document_content(
                        link.cloud_token, markdown, base_path=base_path, update_mode="full",
                    )
                    markdown_tables_rendered = table_render_repair_required
                    await self._rebuild_block_state(
                        task=task, docx_service=docx_service, document_id=link.cloud_token,
                        markdown=markdown, base_path=base_path, file_path=path, user_id_type="open_id",
                    )

        if resource_signature != self._calculate_local_resource_signature(markdown, base_path):
            raise RuntimeError("上传期间引用资源发生变化，未确认同步")
        if not imported_doc and initial_revision and document.revision==initial_revision:
            raise RuntimeError("在线文档未取得新修订回执，保留待上传状态")
        original_import = imported_doc and not (
            references.originals or resource_signature or has_uploadable_images or table_render_repair_required
        )
        synced_at = link.updated_at if original_import else time.time()
        cloud_revision = self._build_cloud_revision(
            link.cloud_token,
            synced_at,
            local_images_uploaded=has_uploadable_images,
            markdown_tables_rendered=markdown_tables_rendered,
        )
        cloud_revision = stamp_revision(cloud_revision, document.revision)
        upload_parent = await self._resolve_cloud_parent(task, path, drive_service)
        await self._link_service.upsert_link(
            local_path=str(path),
            cloud_token=link.cloud_token,
            cloud_type=link.cloud_type,
            task_id=task.id,
            updated_at=synced_at,
            cloud_parent_token=upload_parent,
            local_hash=file_hash,
            local_size=file_size,
            local_mtime=mtime,
            cloud_revision=cloud_revision,
            # The verified revision is the receipt. A local completion time is not a server timestamp.
            cloud_mtime=link.cloud_mtime if original_import else 0.0,
            local_resource_signature=resource_signature,
            resource_sync_revision=cloud_revision,
        )
        if imported_doc:
            guard.finish()
        status.completed_files += 1
        self._record_event(status, SyncFileEvent(path=str(path), status="uploaded"), task)
        logger.info("上传完成: task_id={} path={}", task.id, path)


__all__ = ["SyncMarkdownUploadService"]
