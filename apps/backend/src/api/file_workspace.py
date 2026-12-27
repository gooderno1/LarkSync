"""Local task file tools. No arbitrary paths, cloud IDs or destination folders in requests."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

from src.api import sync_tasks as sync
from src.services.feishu_client import FeishuClient, cloud_root_scope
from src.services.file_versions import (
    Comparison,
    FileVersions,
    VersionChoice,
    VersionPage,
)
from src.services.file_workspace import FileWorkspace, Selection, WorkspaceError
from src.services.transfer_guard import LocalChangeError

router = APIRouter(prefix="/sync/tasks/{task_id}/files", tags=["files"])
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class PageRequest(Selection):
    cursor: str | None = Field(default=None, pattern=r"^[0-9]{1,19}$")


class CompareRequest(Selection):
    choice: VersionChoice


class CopyRequest(CompareRequest):
    selected_hash: Digest


class RestoreRequest(CopyRequest):
    current_hash: Digest


@asynccontextmanager
async def workspace(task_id: str, *, writing: bool = False, exclusive: bool = False, recovery: bool = False):
    try:
        with sync.runner.file_operation(task_id) if writing or exclusive else nullcontext():
            task = await sync.service.get_task(task_id)
            if not task:
                raise HTTPException(404, detail="请重新选择同步任务")
            if writing:
                sync._enforce_task_runtime(
                    sync_mode=task.sync_mode,
                    cloud_folder_token=task.cloud_folder_token,
                    path_sync_rules=task.path_sync_rules,
                    delete_policy=task.delete_policy,
                )
            roots = await sync.service.local_roots_for_protection() if recovery or writing else ()
            ws = FileWorkspace(
                task,
                sync.runner._link_service,
                roots=roots,
                ignore_hidden=sync.ConfigManager.get().config.ignore_hidden_cache_paths,
            )
            with cloud_root_scope(task.cloud_folder_token):
                yield ws
    except HTTPException:
        raise
    except (WorkspaceError, LocalChangeError) as exc:
        raise HTTPException(409, detail=str(exc)) from None
    except Exception:
        raise HTTPException(502, detail="操作未确认，请检查网络、权限和本地空间后核对文件状态") from None


@asynccontextmanager
async def versions(task_id: str, req: Selection, *, writing: bool = False, recovery: bool = False):
    async with workspace(task_id, writing=writing, recovery=recovery) as ws:
        selected = await ws.resolve(req.path, req.binding)
        client = FeishuClient()
        try:
            yield FileVersions(ws, client), selected
        finally:
            await client.close()


@router.get("")
async def search(
    task_id: str,
    q: str = Query("", max_length=512),
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
):
    async with workspace(task_id) as ws:
        return await ws.search(q, offset, limit)


@router.post("/versions")
async def versions_list(task_id: str, req: PageRequest) -> VersionPage:
    async with versions(task_id, req) as (svc, selected):
        return await svc.listing(selected, req.cursor)


@router.post("/compare")
async def compare_version(task_id: str, req: CompareRequest) -> Comparison:
    async with versions(task_id, req) as (svc, selected):
        return await svc.compare(selected, req.choice)


@router.post("/copy")
async def copy_version(task_id: str, req: CopyRequest) -> dict[str, str]:
    async with versions(task_id, req, recovery=True) as (svc, selected):
        return {"path": str(await svc.save_copy(selected, req.choice, req.selected_hash))}


@router.post("/restore")
async def restore_version(task_id: str, req: RestoreRequest) -> dict[str, str]:
    async with versions(task_id, req, writing=True) as (svc, selected):
        return {"version": await svc.restore(selected, req.choice, req.current_hash, req.selected_hash)}
