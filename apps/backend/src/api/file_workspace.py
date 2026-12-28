"""Local task file tools. No arbitrary paths, cloud IDs or destination folders in requests."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from src.api import sync_tasks as sync
from src.services.sync_download_orchestration_service import close_download_services
from src.services.collaboration import Action as CollaborationAction
from src.services.collaboration import Collaboration, CollaborationReport
from src.services.docx_service import DocxService
from src.services.drive_service import DriveService
from src.services.feishu_client import FeishuClient, cloud_root_scope
from src.services.file_downloader import FileDownloader
from src.services.file_versions import (
    Comparison,
    FileVersions,
    VersionChoice,
    VersionPage,
)
from src.services.file_workspace import FileWorkspace, Selection, WorkspaceError
from src.services.import_task_service import ImportTaskService
from src.services.legacy_documents import Decision, LegacyDocuments, Review
from src.services.reference_graph import WorksetReport
from src.services.sync_link_service import stream_task_links
from src.services.transfer_guard import LocalChangeError
from src.services.workset_archive import Mode, PinEntry, Recovery
from src.services.worksets import CloudProof, Worksets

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
    pending: bool = Query(False),
    review: Literal["", "waiting", "review_required", "identity_review", "failed", "shared"] = Query(""),
):
    async with workspace(task_id) as ws:
        return await ws.search(q, offset, limit, pending=pending, review=review)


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


class LegacyRequest(Selection):
    action: Decision | None = None
    proof: Digest | None = None


@router.post("/review")
async def review_document(task_id: str, req: LegacyRequest) -> Review:
    async with workspace(
        task_id,
        writing=req.action in {"cloud", "local", "verify"},
        exclusive=req.action is not None,
        recovery=True,
    ) as ws:
        bound = await ws.resolve(req.path, req.binding)
        runtime = sync.runner._resolve_download_runtime_services()
        try:
            parent, member = await ws.member(runtime.drive_service, bound)
            if not member.modified_time or not member.modified_time.isdecimal():
                raise WorkspaceError("飞书未提供有效的更新时间")
            mtime = float(member.modified_time)
            while mtime >= 1e11:
                mtime /= 1000

            async def validate():
                new_parent, fresh = await ws.member(runtime.drive_service, bound)
                if (new_parent, fresh.modified_time, fresh.name) != (parent, member.modified_time, member.name):
                    raise WorkspaceError("云端已发生变化，请重新核对")

            from src.services.binding_index import BindingIndex

            mapping = BindingIndex([
                link async for link in stream_task_links(ws.links, task_id) if ws.row(link)
            ]).unambiguous()
            mapping[bound.link.cloud_token] = bound.path
            report = await LegacyDocuments(ws, runtime.docx_service, runtime.transcoder).inspect(
                bound,
                mapping,
                action=req.action,
                manual=True,
                drive=runtime.drive_service,
                proof=req.proof,
                mtime=mtime,
                cloud_name=member.name,
                cloud_parent=parent,
                check_member=validate,
            )
            if report.verified and req.action == "local":
                sync.runner.queue_local_change(task_id, bound.path)
            return report
        finally:
            await close_download_services(runtime)


class ProofRequest(Selection):
    proof: Digest


class PinRequest(ProofRequest):
    mode: Mode


class RecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Digest


@router.post("/references")
async def references(task_id: str, req: Selection) -> WorksetReport:
    async with workspace(task_id, exclusive=True, recovery=True) as ws:
        return await Worksets(ws).inspect(await ws.resolve(req.path, req.binding))


@router.post("/verify-references")
async def verify_references(task_id: str, req: ProofRequest) -> WorksetReport:
    async with workspace(task_id, exclusive=True, recovery=True) as ws:
        bound = await ws.resolve(req.path, req.binding)
        client = FeishuClient()
        try:
            proof = CloudProof(
                DriveService(client=client), FileDownloader(client=client), DocxService(client=client)
            )
            return await Worksets(ws).verify(bound, req.proof, proof)
        finally:
            await client.close()


@router.post("/pin")
async def pin(task_id: str, req: PinRequest) -> PinEntry:
    async with workspace(task_id, exclusive=True, recovery=True) as ws:
        return await Worksets(ws).pin(await ws.resolve(req.path, req.binding), req.proof, mode=req.mode)


@router.get("/pins")
async def pins(task_id: str) -> list[PinEntry]:
    async with workspace(task_id, recovery=True) as ws:
        return await Worksets(ws).listing()


@router.post("/recover")
async def recover(task_id: str, req: RecoveryRequest) -> Recovery:
    async with workspace(task_id, exclusive=True, recovery=True) as ws:
        return await Worksets(ws).restore(req.id)


class CollaborationRequest(Selection):
    action: CollaborationAction | None = None
    proof: Digest | None = None


@router.post("/collaboration")
async def collaborate(task_id: str, req: CollaborationRequest) -> CollaborationReport:
    async with workspace(task_id, writing=req.action is not None, exclusive=True, recovery=True) as ws:
        bound = await ws.resolve(req.path, req.binding)
        runtime = sync.runner._resolve_download_runtime_services()
        imports = ImportTaskService()
        try:
            service = Collaboration(
                ws,
                runtime.drive_service,
                runtime.docx_service,
                runtime.transcoder,
                runtime.file_downloader,
                imports,
            )
            return await service.inspect(bound, action=req.action, proof=req.proof)
        finally:
            await imports.close()
            await close_download_services(runtime)
