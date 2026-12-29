"""Account-scoped dry run; never enters the scheduler or contacts Drive."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from src.core.config import ConfigManager, SyncMode, UploadLimitMiB
from src.services.sync_link_service import SyncLinkService, stream_task_links
from src.services.sync_path_mode import PathSyncRule, normalize_path_rules
from src.services.sync_scope import SyncScope, normalize_sync_scope
from src.services.sync_scope_preview import ScopePreview, scan_scope
from src.services.sync_task_service import SyncTaskItem, SyncTaskService

router = APIRouter(prefix="/sync", tags=["sync"])


class ScopePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str | None = None
    local_path: str = Field(min_length=1)
    sync_scope: SyncScope
    sync_mode: SyncMode | None = None
    md_sync_mode: Literal["native", "enhanced", "download_only", "doc_only"] | None = None
    ignored_subpaths: list[str] | None = None
    path_sync_rules: list[PathSyncRule] | None = Field(default=None, max_length=500)
    default_max_upload_mib: UploadLimitMiB | None = None


class ScopePreviewResponse(BaseModel):
    data: ScopePreview


@router.post("/tasks/scope-preview")
async def preview_scope(payload: ScopePreviewRequest) -> ScopePreviewResponse:
    root = Path(payload.local_path).expanduser()
    if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
        raise HTTPException(status_code=400, detail="请选择可读取的本地绝对目录，不能使用目录链接")
    service = SyncTaskService()
    existing = None
    bindings = {}
    if payload.task_id:
        existing = await service.get_task(payload.task_id)
        if not existing:
            raise HTTPException(status_code=404, detail="当前账号下未找到任务")
        if root != Path(existing.local_path).expanduser():
            raise HTTPException(status_code=400, detail="任务根目录已改变，请单独确认目录后再预览范围")
        async for link in stream_task_links(SyncLinkService(), payload.task_id):
            if link.cloud_type != "folder":
                bindings[Path(link.local_path)] = link.local_size
    config = ConfigManager.get().config

    def project() -> ScopePreview:
        ignored = payload.ignored_subpaths
        if ignored is None and existing:
            ignored = existing.ignored_subpaths
        rules = payload.path_sync_rules
        if rules is None and existing:
            rules = existing.path_sync_rules
        task = SyncTaskItem(
            id=payload.task_id or "", name=None, local_path=str(root), cloud_folder_token="",
            cloud_folder_name=None, base_path=None, update_mode="auto", enabled=False,
            created_at=0, updated_at=0,
            sync_mode=payload.sync_mode.value if payload.sync_mode else (
                existing.sync_mode if existing else "bidirectional"),
            md_sync_mode=payload.md_sync_mode or (existing.md_sync_mode if existing else "native"),
            ignored_subpaths=service._normalize_ignored_subpaths(str(root), ignored),
            path_sync_rules=normalize_path_rules(str(root), rules or []),
            sync_scope=normalize_sync_scope(str(root), payload.sync_scope),
            default_max_upload_mib=payload.default_max_upload_mib or config.default_max_upload_mib,
        )
        return scan_scope(task, bindings, ignore_hidden=config.ignore_hidden_cache_paths)

    try:
        return ScopePreviewResponse(data=await asyncio.to_thread(project))
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail="无法读取目录或核对范围，请检查目录及相对路径") from exc
