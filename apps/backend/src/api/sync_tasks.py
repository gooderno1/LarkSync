from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query

from src.api.sync_task_models import (
    LogFileEntry,
    LogFileResponse,
    MarkdownReplaceRequest,
    SyncLogResponse,
    SyncTaskCreateRequest,
    SyncTaskDiagnosticsResponse,
    SyncTaskFolderResponse,
    SyncTaskOverviewResponse,
    SyncTaskResponse,
    SyncTaskStatusResponse,
    SyncTaskUpdateRequest,
)
from src.core.config import ConfigManager
from src.core.file_manager import open_directory_in_file_manager as _open_directory_in_file_manager
from src.core.logging import get_log_file
from src.core.runtime_safety import validate_task_runtime
from src.services.docx_service import DocxService, DocxServiceError
from src.services.log_reader import prune_log_file, read_log_entries
from src.services.sync_event_store import SyncEventStore
from src.services.sync_task_diagnostics_service import (
    build_sync_log_response,
    build_task_diagnostics_response,
    list_task_overviews,
)
from src.services.sync_link_service import SyncLinkService, stream_task_links
from src.services.sync_run_event_service import SyncRunEventService
from src.services.sync_run_service import SyncRunItem, SyncRunService
from src.services.sync_runner import SyncTaskRunner
from src.services.sync_task_service import (
    SyncTaskItem,
    SyncTaskService,
    SyncTaskValidationError,
)
from src.services.sync_task_check_state_service import SyncTaskCheckStateService
from src.services.sync_tombstone_service import SyncTombstoneService
from src.services.sync_path_mode import PathSyncRule, mode_supports_direction
from src.services.sync_task_browse_service import SyncTaskBrowseResponse, browse_task_entries

router = APIRouter(prefix="/sync", tags=["sync"])
service = SyncTaskService()
check_state_service = SyncTaskCheckStateService()
runner = SyncTaskRunner(task_service=service, check_state_service=check_state_service)
event_store = SyncEventStore()
run_event_service = SyncRunEventService()
run_service = SyncRunService()


async def _task_edit(task_id: str):
    if task_id in runner._workspace_tasks or task_id in runner._editing_tasks:
        raise HTTPException(status_code=409, detail="请等待当前文件操作或任务修改完成")
    runner._editing_tasks.add(task_id)
    try:
        yield
    finally:
        runner._editing_tasks.discard(task_id)


def _enforce_task_runtime(
    *,
    sync_mode: str,
    cloud_folder_token: str,
    delete_policy: str | None,
    path_sync_rules: list[PathSyncRule] | None = None,
) -> None:
    if path_sync_rules:
        upload = mode_supports_direction(sync_mode, "upload") or any(mode_supports_direction(rule.sync_mode, "upload") for rule in path_sync_rules)
        download = mode_supports_direction(sync_mode, "download") or any(mode_supports_direction(rule.sync_mode, "download") for rule in path_sync_rules)
        sync_mode = "bidirectional" if upload and download else "upload_only" if upload else "download_only"
    issues = validate_task_runtime(
        ConfigManager.get().config,
        sync_mode=sync_mode,
        cloud_folder_token=cloud_folder_token,
        delete_policy=delete_policy,
    )
    if issues:
        raise HTTPException(status_code=403, detail="；".join(issues))

def _task_update_requires_restart(payload: SyncTaskUpdateRequest) -> bool:
    return any(
        value is not None
        for value in (
            payload.local_path,
            payload.cloud_folder_token,
            payload.cloud_folder_name,
            payload.base_path,
            payload.sync_mode,
            payload.update_mode,
            payload.md_sync_mode,
            payload.ignored_subpaths,
            payload.path_sync_rules,
            payload.sync_scope,
            payload.delete_policy,
            payload.delete_grace_minutes,
        )
    )


@router.get("/tasks", response_model=list[SyncTaskResponse])
async def list_tasks() -> list[SyncTaskResponse]:
    items = await service.list_tasks()
    return [SyncTaskResponse.from_item(item) for item in items]


@router.get("/tasks/status", response_model=list[SyncTaskStatusResponse])
async def list_task_status() -> list[SyncTaskStatusResponse]:
    statuses = runner.list_statuses()
    visible_ids = {item.id for item in await service.list_tasks()}
    return [
        SyncTaskStatusResponse.from_status(status)
        for task_id, status in statuses.items()
        if task_id in visible_ids
    ]


@router.get("/tasks/overview", response_model=list[SyncTaskOverviewResponse])
async def list_task_overview() -> list[SyncTaskOverviewResponse]:
    items = await service.list_tasks()
    return await list_task_overviews(
        items=items,
        statuses=runner.list_statuses(),
        run_service=run_service,
        check_state_service=check_state_service,
    )


@router.get("/tasks/{task_id}/diagnostics", response_model=SyncTaskDiagnosticsResponse)
async def get_task_diagnostics(
    task_id: str,
    limit: int = Query(default=200, ge=1, le=1000, description="返回事件条数"),
    run_id: str = Query(default="", description="指定运行 ID，仅返回该次运行数据"),
    include_events: bool = Query(default=True, description="是否返回 recent_events"),
    include_problems: bool = Query(default=True, description="是否返回 problems"),
) -> SyncTaskDiagnosticsResponse:
    item = await service.get_task(task_id)
    if not item:
        raise HTTPException(status_code=404, detail="Task not found")
    return await build_task_diagnostics_response(
        item=item,
        status=runner.get_status(task_id),
        task_id=task_id,
        limit=limit,
        run_id=run_id,
        include_events=include_events,
        include_problems=include_problems,
        run_service=run_service,
        run_event_service=run_event_service,
        event_store=event_store,
        check_state=(await check_state_service.get_many([task_id])).get(task_id),
    )


@router.post("/tasks/{task_id}/open-local-folder", response_model=SyncTaskFolderResponse)
async def open_task_local_folder(task_id: str) -> SyncTaskFolderResponse:
    item = await service.get_task(task_id)
    if not item:
        raise HTTPException(status_code=404, detail="Task not found")
    folder = Path(item.local_path)
    try:
        _open_directory_in_file_manager(folder)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"打开目录失败: {exc}") from exc
    return SyncTaskFolderResponse(path=item.local_path)


@router.post("/tasks", response_model=SyncTaskResponse)
async def create_task(payload: SyncTaskCreateRequest) -> SyncTaskResponse:
    config = ConfigManager.get().config
    _enforce_task_runtime(
        sync_mode=payload.sync_mode.value,
        cloud_folder_token=payload.cloud_folder_token,
        path_sync_rules=payload.path_sync_rules,
        delete_policy=(
            payload.delete_policy.value
            if payload.delete_policy
            else config.delete_policy.value
        ),
    )
    try:
        item = await service.create_task(
            name=payload.name,
            local_path=payload.local_path,
            cloud_folder_token=payload.cloud_folder_token,
            cloud_folder_name=payload.cloud_folder_name,
            base_path=payload.base_path,
            sync_mode=payload.sync_mode.value,
            update_mode=payload.update_mode,
            md_sync_mode=payload.md_sync_mode,
            ignored_subpaths=payload.ignored_subpaths,
            path_sync_rules=payload.path_sync_rules,
            sync_scope=payload.sync_scope,
            delete_policy=payload.delete_policy.value if payload.delete_policy else None,
            delete_grace_minutes=payload.delete_grace_minutes,
            is_test=payload.is_test,
            enabled=payload.enabled,
        )
    except SyncTaskValidationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if item.enabled and await service.can_auto_start(item):
        runner.start_task(item)
    return SyncTaskResponse.from_item(item)


async def _require_no_pair(task_id: str, links: SyncLinkService) -> None:
    async for link in stream_task_links(links, task_id):
        if link.pair_role:
            raise HTTPException(409,detail="请先在文件与版本中撤回协作切换、解除关联，再更换根目录或重置映射")


@router.patch("/tasks/{task_id}", response_model=SyncTaskResponse, dependencies=[Depends(_task_edit)])
async def update_task(task_id: str, payload: SyncTaskUpdateRequest) -> SyncTaskResponse:
    should_restart = _task_update_requires_restart(payload)
    current = await service.get_task(task_id)
    if not current:
        raise HTTPException(status_code=404, detail="Task not found")
    if ((payload.local_path is not None and payload.local_path != current.local_path)
            or (payload.cloud_folder_token is not None and payload.cloud_folder_token != current.cloud_folder_token)):
        await _require_no_pair(task_id, SyncLinkService())
    config = ConfigManager.get().config
    _enforce_task_runtime(
        sync_mode=payload.sync_mode.value if payload.sync_mode else current.sync_mode,
        cloud_folder_token=payload.cloud_folder_token or current.cloud_folder_token,
        path_sync_rules=payload.path_sync_rules if payload.path_sync_rules is not None else current.path_sync_rules,
        delete_policy=(
            payload.delete_policy.value
            if payload.delete_policy
            else current.delete_policy or config.delete_policy.value
        ),
    )
    try:
        item = await service.update_task(
            task_id,
            name=payload.name,
            local_path=payload.local_path,
            cloud_folder_token=payload.cloud_folder_token,
            cloud_folder_name=payload.cloud_folder_name,
            base_path=payload.base_path,
            sync_mode=payload.sync_mode.value if payload.sync_mode else None,
            update_mode=payload.update_mode,
            md_sync_mode=payload.md_sync_mode,
            ignored_subpaths=payload.ignored_subpaths,
            path_sync_rules=payload.path_sync_rules,
            sync_scope=payload.sync_scope,
            delete_policy=payload.delete_policy.value if payload.delete_policy else None,
            delete_grace_minutes=payload.delete_grace_minutes,
            is_test=payload.is_test,
            enabled=payload.enabled,
        )
    except SyncTaskValidationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not item:
        raise HTTPException(status_code=404, detail="Task not found")
    if payload.enabled is False:
        runner.cancel_task(task_id)
    elif item.enabled and await service.can_auto_start(item):
        if should_restart:
            runner.restart_task(item, reason="任务配置已更新，正在应用新配置")
        else:
            runner.start_task(item)
    return SyncTaskResponse.from_item(item)


@router.delete("/tasks/{task_id}", dependencies=[Depends(_task_edit)])
async def delete_task(task_id: str) -> dict:
    if await service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="Task not found")
    runner.cancel_task(task_id)
    deleted = await service.delete_task(task_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Task not found")
    link_service = SyncLinkService()
    tombstone_service = SyncTombstoneService()
    await link_service.delete_by_task(task_id)
    await tombstone_service.delete_by_task(task_id)
    return {"status": "deleted"}


@router.post("/tasks/{task_id}/reset-links", dependencies=[Depends(_task_edit)])
async def reset_task_links(task_id: str) -> dict:
    """清除指定任务的所有同步映射（SyncLink），用于修复上传位置错误等问题。

    清除后下一次同步会重新建立映射关系。
    """
    item = await service.get_task(task_id)
    if not item:
        raise HTTPException(status_code=404, detail="Task not found")
    link_service = SyncLinkService()
    tombstone_service = SyncTombstoneService()
    if task_id in runner._running_tasks:
        raise HTTPException(409, detail="请等待同步操作完成再重置映射")
    await _require_no_pair(task_id, link_service)
    count = await link_service.delete_by_task(task_id)
    await tombstone_service.delete_by_task(task_id)
    # 同时清除初始扫描标记，确保下次上传调度重新扫描
    runner._initial_upload_scanned.discard(task_id)
    runner._cloud_folder_cache = {
        k: v for k, v in runner._cloud_folder_cache.items() if k[0] != task_id
    }
    return {"status": "ok", "deleted_links": count}


@router.post("/tasks/{task_id}/run", response_model=SyncTaskStatusResponse)
async def run_task(task_id: str) -> SyncTaskStatusResponse:
    item = await service.get_task(task_id)
    if not item:
        raise HTTPException(status_code=404, detail="Task not found")
    if item.sync_scope_error:
        raise HTTPException(status_code=409, detail=item.sync_scope_error)
    config = ConfigManager.get().config
    _enforce_task_runtime(
        sync_mode=item.sync_mode,
        cloud_folder_token=item.cloud_folder_token,
        path_sync_rules=item.path_sync_rules,
        delete_policy=item.delete_policy or config.delete_policy.value,
    )
    status = runner.start_task(item)
    return SyncTaskStatusResponse.from_status(status)


@router.get("/tasks/{task_id}/status", response_model=SyncTaskStatusResponse)
async def get_task_status(task_id: str) -> SyncTaskStatusResponse:
    if await service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="Task not found")
    status = runner.get_status(task_id)
    return SyncTaskStatusResponse.from_status(status)


@router.get("/tasks/{task_id}", response_model=SyncTaskResponse)
async def get_task(task_id: str) -> SyncTaskResponse:
    item = await service.get_task(task_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return SyncTaskResponse.from_item(item)


@router.get("/tasks/{task_id}/entries", response_model=SyncTaskBrowseResponse)
async def get_task_entries(
    task_id: str,
    path: str = Query(default=""),
    search: str = Query(default="", max_length=200),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> SyncTaskBrowseResponse:
    item = await service.get_task(task_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Task not found")
    links = await SyncLinkService().list_by_task(task_id)
    try:
        return await asyncio.to_thread(browse_task_entries, item, links, path=path, search=search, offset=offset, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取任务目录：{exc}") from exc


@router.post("/markdown/replace")
async def replace_markdown(payload: MarkdownReplaceRequest) -> dict:
    from contextlib import nullcontext
    from src.services.sync_markdown_upload_service import restricted_references
    from src.services.sync_path_mode import allows_resource_upload, resource_scope

    path = Path(payload.markdown_path).expanduser()
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=400, detail="Markdown 路径无效")

    base_path = payload.base_path
    task = None
    if payload.task_id:
        task = await service.get_task(payload.task_id)
        if not task:
            raise HTTPException(status_code=404, detail="当前账号下未找到任务")
        if not allows_resource_upload(path, task):
            raise HTTPException(status_code=403, detail="当前范围、同步方向或上传上限不允许此操作")
        base_path = base_path or task.base_path or task.local_path
    elif path.stat().st_size > ConfigManager.get().config.default_max_upload_mib * 1024**2:
        raise HTTPException(status_code=403, detail="文件超过默认上传上限")
    if not base_path:
        base_path = path.parent.as_posix()

    markdown = path.read_text(encoding="utf-8")
    if task and restricted_references(task, path, markdown):
        raise HTTPException(status_code=403, detail="引用文件不符合上传规则，已保留原文档")
    docx_service = DocxService()
    try:
        with resource_scope(task) if task else nullcontext():
            await docx_service.replace_document_content(
                payload.document_id,
                markdown,
                user_id_type=payload.user_id_type,
                base_path=base_path,
                update_mode=payload.update_mode,
            )
    except DocxServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        await docx_service.close()
    return {"status": "ok"}


@router.get("/logs/sync", response_model=SyncLogResponse)
async def read_sync_logs(
    limit: int = Query(default=50, ge=1, le=2000, description="返回条数"),
    offset: int = Query(default=0, ge=0, description="跳过前N条"),
    status: str = Query(default="", description="按状态筛选"),
    statuses: list[str] = Query(default_factory=list, description="按状态筛选（可多选）"),
    search: str = Query(default="", description="关键词搜索"),
    task_id: str = Query(default="", description="任务 ID 过滤"),
    task_ids: list[str] = Query(default_factory=list, description="任务 ID 多选过滤"),
    run_id: str = Query(default="", description="运行 ID 过滤"),
    run_ids: list[str] = Query(default_factory=list, description="运行 ID 多选过滤"),
    order: str = Query(default="desc", description="排序: desc=最新优先, asc=最早优先"),
    since: float | None = Query(default=None, ge=0, description="起始 Unix 时间戳（含）"),
    until: float | None = Query(default=None, ge=0, description="结束 Unix 时间戳（含）"),
) -> SyncLogResponse:
    """读取同步日志（持久化 JSONL）。"""
    config = ConfigManager.get().config
    return await build_sync_log_response(
        limit=limit,
        offset=offset,
        status=status,
        statuses=statuses,
        search=search,
        task_id=task_id,
        task_ids=task_ids,
        run_id=run_id,
        run_ids=run_ids,
        order=order,
        since=since,
        until=until,
        retention_days=int(config.sync_log_retention_days or 0),
        warn_size_mb=int(config.sync_log_warn_size_mb or 0),
        event_store=event_store,
        run_event_service=run_event_service,
    )


@router.get("/logs/file", response_model=LogFileResponse)
async def read_log_file(
    limit: int = Query(default=50, ge=1, le=2000, description="返回条数"),
    offset: int = Query(default=0, ge=0, description="跳过前N条"),
    level: str = Query(default="", description="按级别筛选 (INFO/WARNING/ERROR)"),
    search: str = Query(default="", description="关键词搜索"),
    order: str = Query(default="desc", description="排序: desc=最新优先, asc=最早优先"),
) -> LogFileResponse:
    """读取 loguru 日志文件，支持分页返回最近的日志条目。"""
    log_file = get_log_file()
    if not log_file.exists():
        return LogFileResponse(total=0, items=[])
    config = ConfigManager.get().config
    retention_days = int(config.system_log_retention_days or 1)
    if retention_days <= 0:
        retention_days = 1
    prune_log_file(log_file, retention_days=retention_days, min_interval_seconds=120)
    total, entries = read_log_entries(
        log_file,
        limit=limit,
        offset=offset,
        level=level,
        search=search,
        order=order,
    )
    items = [
        LogFileEntry(timestamp=ts, level=lvl, message=msg)
        for ts, lvl, msg in entries
    ]
    return LogFileResponse(total=total, items=items)
