import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api.problems import router
from src.api.sync_task_models import SyncLogEntry
from src.core.account_context import account_scope
from src.db.models import SyncRun, SyncTask
from src.db.session import get_session_maker, init_db
from src.services.problem_service import ProblemService
from src.services.sync_event_store import SyncEventRecord
from src.services.sync_run_event_service import SyncRunEventService
from src.services.upload_limits import refusal_message


@pytest.mark.parametrize(("message", "group"), [
    (refusal_message(1061101), "quota"),
    ('上传文件请求失败 (http=400): {"code":1061043}', "size"),
    ('上传文件请求失败 (http=400): {"code":1061043', None),
    ("network 1061101", None),
])
def test_log_classification_uses_the_same_evidence_as_the_problem_center(message, group):
    row = SyncLogEntry(task_id="a", task_name="t", path="permissions", timestamp=0, status="failed", message=message)
    assert row.model_dump()["upload_limit"] == group
    row.status = "uploaded"
    assert row.model_dump()["upload_limit"] is None


def test_file_names_cannot_change_the_direction_or_error_code():
    classify = ProblemService.classify_event
    message = "上次创建结果未核对，已阻止重复创建，请检查云端文件与同步关系"
    result = classify("failed", "scope/HTTP 403/download.pdf", message, operation_hint="upload")
    assert result.category == "upload"
    assert result.normalized_error_code == "failed"
    unknown = classify("failed", "download/unknown.md", "获取文件清单失败: unknown error.")
    assert unknown.category == "system"


@pytest.mark.asyncio
async def test_group_across_pages_scope_and_recovery(tmp_path):
    db = f"sqlite+aiosqlite:///{(tmp_path / 'group.db').as_posix()}"
    engine = await init_db(db)
    sessions = get_session_maker(db)
    problems = ProblemService(sessions)
    events = SyncRunEventService(sessions)
    app = FastAPI()
    app.include_router(router)
    app.state.problem_service = problems
    old = "上传文件请求失败 (http=400): " + json.dumps({"msg": "rejected", "code": 1061101})
    pending = "上次创建结果未核对，已阻止重复创建，请检查云端文件与同步关系"
    rows = [
        ("a.pdf", old), ("a.pdf", pending), ("b.md", refusal_message(1061101)),
        ("c.bin", refusal_message(1061043)), ("d.bin", pending), ("a.pdf", "上传失败 HTTP 503"),
        ("e.md", old[:-2]), ("f.md", "上传未知错误，日志含数字 1061101"),
    ]

    def event(i, name, msg, status="failed", owner="test"):
        return SyncEventRecord(
            timestamp=10+i, task_id=owner, task_name="synthetic", account_id=owner,
            status=status, path=str(tmp_path / name), message=msg, run_id=owner,
        )

    for owner in ("test", "else"):
        with account_scope(owner):
            async with sessions() as session:
                session.add(SyncTask(
                    id=owner, name="test", local_path=str(tmp_path), cloud_folder_token="fake", enabled=True,
                    sync_mode="bidirectional", owner_device_id="test", is_test=True, account_id=owner,
                    created_at=1.0, updated_at=1.0,
                ))
                session.add(SyncRun(
                    run_id=owner, task_id=owner, state="failed", trigger_source="scheduled_upload",
                    started_at=1, finished_at=200, created_at=1, updated_at=200, account_id=owner,
                ))
                await session.commit()
            await events.append_batch([event(i, k, m, owner=owner) for i, (k, m) in enumerate(rows)])
            await problems.refresh_sources()
    with account_scope("test"):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async def get(**kwargs):
                result = await client.get("/problems", params=kwargs)
                assert result.status_code == 200
                return result.json()
            all_rows = await get()
            assert all_rows["total"] == 8
            first = await get(storage="quota", limit=1)
            assert first["total"] == 2
            assert first["storage"] == {"all": 8, "other": 4, "quota": 2, "size": 1, "related": 1}
            assert len(first["items"]) == 1
            assert first["items"][0]["account_id"] == "test"
            assert (await get(storage="quota", offset=1))["items"][0]["id"] != first["items"][0]["id"]
            assert (await get(storage="size"))["total"] == 1
            others = await get(storage="other")
            assert others["total"] == 4
            assert (await get(storage="quota", search="b.md"))["total"] == 1
            assert (await get(storage="all"))["total"] == 8
            assert (await get(storage="all", task_id="other"))["storage"]["quota"] == 0
            assert (await client.get("/problems?storage=typo")).status_code == 422
            assert (await problems.get_summary())["unresolved"] == 8
            await events.append_batch([event(100, "a.pdf", "ok", status="uploaded")])
            await problems.refresh_sources()
            after = await get(storage="quota")
            assert after["total"] == 1
            assert after["storage"]["related"] == 0
            assert after["storage"]["all"] == 5
    await engine.dispose()
