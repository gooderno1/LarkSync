"""Production API wiring and handoff from the watcher queue in an isolated database."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from src.db.models import NotificationRecord, ProblemRecord, SyncTask
from src.services.file_workspace import FileWorkspace
from src.services.problem_service import ProblemService
from src.services.sync_event_store import SyncEventRecord
from src.services.sync_run_event_service import SyncRunEventService
from test_legacy_file_bindings import Docs, isolated_links, node, task  # noqa:F401
from test_legacy_review_regressions import complete_drive
from test_upgrade_review_flow import new_runner, pending_file

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("mode", ["new", "watcher", "offline"])
async def test_retry_only_before_transfer_dispatch(tmp_path, links, mode):
    root = tmp_path / "w"
    await pending_file(links, root)
    drive = complete_drive([node("id", "A", "docx")])
    some = root / "some.bin"
    some.write_bytes(b"edited")
    if mode != "new":
        await links.upsert_link(
            str(some), "some", "file", "task", local_hash="a" * 64, local_size=6, local_mtime=5
        )
    runner = new_runner(links, drive)
    if mode == "watcher":
        runner._initial_upload_scanned.add("task")
        runner.queue_local_change("task", some, 1)
    t = task(root, sync_mode="upload_only", delete_policy="off", last_run_at=time.time())
    prefill = runner._upload_orchestration_service._prefill_links_from_cloud = AsyncMock(
        side_effect=[TimeoutError("temporary scan failure"), None]
    )
    target = runner._upload_orchestration_service._upload_path = AsyncMock()
    await runner.run_scheduled_upload(t)
    state = runner.get_status("task")
    first = (state.state, str(some) in runner._pending_uploads.get("task", {}))
    await runner.run_scheduled_upload(t)
    assert first == ("failed", True) and target.await_count == 1
    assert prefill.await_count == 2


@pytest.mark.parametrize("action", ["verify", "local", "cloud"])
async def test_manual_verification_and_adoption_recover_the_exact_review_failure(
    tmp_path, links, action, monkeypatch
):
    import httpx
    from fastapi import FastAPI
    from src.api import file_workspace as api
    from src.api import sync_tasks as sync

    root = tmp_path / "w"
    p = await pending_file(links, root, b"# id" if action == "verify" else b"other")
    t = task(root, sync_mode="bidirectional", delete_policy="off", last_run_at=time.time())
    sessions = links._session_maker
    async with sessions() as db:
        db.add(
            SyncTask(
                id="task",
                name="test",
                local_path=str(root),
                cloud_folder_token="root",
                sync_mode="bidirectional",
                update_mode="full",
                md_sync_mode="enhanced",
                owner_device_id="synthetic",
                is_test=True,
                enabled=True,
                created_at=1.0,
                updated_at=1.0,
            )
        )
        await db.commit()
    source = SyncRunEventService(sessions)
    svc = ProblemService(sessions)
    await source.append_batch(
        [
            SyncEventRecord(
                timestamp=10,
                task_id="task",
                task_name="sim",
                status="failed",
                path=str(p),
                message="历史核对读取失败 · test",
                run_id="sim",
            )
        ]
    )
    await svc.refresh_sources()
    async with sessions() as db:
        problem = await db.scalar(select(ProblemRecord))
        assert problem.state == "open" and problem.category == "review"
    docs = Docs()
    drive = complete_drive([node("id", "A", "docx")])
    runner = new_runner(links, drive, docs=docs)
    monkeypatch.setattr(sync, "runner", runner)
    monkeypatch.setattr(sync.service, "get_task", AsyncMock(return_value=t))
    monkeypatch.setattr(sync.service, "local_roots_for_protection", AsyncMock(return_value=(root,)))
    app = FastAPI()
    app.include_router(api.router)
    row = FileWorkspace(t, links).row(await links.get_by_local_path(str(p)))
    data = {"path": row.path, "binding": row.binding}
    url = "/sync/tasks/task/files/review"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test.invalid"
    ) as client:
        prev = await client.post(url, json=data)
        assert prev.status_code == 200, prev.text
        answer = await client.post(url, json=dict(**data, action=action, proof=prev.json()["proof"]))
        assert answer.status_code == 200 and answer.json()["verified"], answer.text
    await runner._flush_pending_events_now()
    await svc.refresh_sources()
    await svc.reconcile_current_state()
    async with sessions() as db:
        problem = await db.scalar(select(ProblemRecord))
        note = await db.scalar(select(NotificationRecord))
        assert problem.state == "resolved" and note.read_at


async def test_runtime_handles_owned_and_injected_clients_separately(monkeypatch):
    from src.services import file_uploader

    owned = SimpleNamespace(close=AsyncMock())
    borrowed = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(file_uploader, "FeishuClient", lambda: owned)
    await file_uploader.FileUploader().close()
    await file_uploader.FileUploader(borrowed).close()
    owned.close.assert_awaited_once()
    borrowed.close.assert_not_awaited()
