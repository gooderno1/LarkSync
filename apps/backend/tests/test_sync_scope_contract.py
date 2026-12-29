"""Exercise persistence with a synthetic database and a runner that cannot sync."""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.api import config as config_api
from src.api import sync_tasks as tasks_api
from src.api.sync_task_models import SyncTaskCreateRequest, SyncTaskUpdateRequest
from src.core.config import AppConfig, ConfigManager
from src.db.models import Account, SyncTask
from src.db.session import get_session_maker, init_db
from src.services.sync_task_service import SyncTaskService


@pytest.fixture
def manager(tmp_path, monkeypatch):
    instance = ConfigManager(tmp_path / "app.json")
    monkeypatch.setattr(ConfigManager, "_instance", instance)
    return instance


@pytest.mark.parametrize("value", [True, 0, 1.25, "5", 1048577])
def test_global_limit_is_a_bounded_integer(value):
    with pytest.raises(ValidationError):
        config_api.ConfigUpdateRequest(default_max_upload_mib=value)
    with pytest.raises(ValidationError):
        AppConfig(default_max_upload_mib=value)


def test_cli_preflight_matches_actual_openapi_and_limit_roundtrip(manager):
    app = FastAPI()
    app.include_router(config_api.router)
    app.include_router(tasks_api.router)
    with TestClient(app) as client:
        schemas = client.get("/openapi.json").json()["components"]["schemas"]
        for model in ("SyncTaskCreateRequest", "SyncTaskUpdateRequest"):
            assert "sync_scope" in schemas[model]["properties"]
        assert "default_max_upload_mib" in schemas["ConfigUpdateRequest"]["properties"]
        assert client.put("/config", json={"default_max_upload_mib": 0}).status_code == 422
        assert client.put("/config", json={"default_max_upload_mib": 33}).status_code == 200
        assert client.put("/config", json={"delete_grace_minutes": 0}).status_code == 200
        assert client.get("/config").json()["default_max_upload_mib"] == 33
        assert manager.reload().default_max_upload_mib == 33


@pytest.mark.asyncio
async def test_paused_account_prevents_automatic_start_and_preserves_task_enablement(
    tmp_path, manager, monkeypatch,
):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'paused-account.db').as_posix()}"
    await init_db(url)
    maker = get_session_maker(url)
    service = SyncTaskService(maker, owner_device_id="dev", owner_open_id=None, account_id="a")
    async with maker() as session:
        session.add(Account(id="a", app_profile_id="p", open_id="owner", paused=True,
                            state="connected", created_at=1.0, updated_at=1.0))
        await session.commit()
    starts = []
    monkeypatch.setattr(tasks_api, "service", service)
    monkeypatch.setattr(tasks_api, "runner", SimpleNamespace(
        start_task=starts.append, restart_task=lambda item, **kwargs: starts.append(item),
        cancel_task=lambda task_id: None,
    ))
    task = await tasks_api.create_task(SyncTaskCreateRequest(
        local_path=str(tmp_path), cloud_folder_token="fld", sync_mode="download_only",
        delete_policy="off", enabled=True, sync_scope={"mode": "selected"},
    ))
    assert task.enabled and not starts
    updated = await tasks_api.update_task(task.id, SyncTaskUpdateRequest(sync_scope={"max_upload_mib": 1}))
    assert updated.enabled and not starts and not await service.list_all_tasks()
    await tasks_api.update_task(task.id, SyncTaskUpdateRequest(enabled=False))
    async with maker() as session:
        (await session.get(Account, "a")).paused = False
        await session.commit()
    updated = await tasks_api.update_task(task.id, SyncTaskUpdateRequest(sync_scope={}))
    assert not updated.enabled and not starts
    await tasks_api.update_task(task.id, SyncTaskUpdateRequest(enabled=True))
    assert len(starts) == 1 and starts[0].enabled
    await tasks_api.update_task(task.id, SyncTaskUpdateRequest(sync_scope={"max_upload_mib": 3}))
    assert len(starts) == 2 and starts[1].sync_scope.max_upload_mib == 3


@pytest.mark.asyncio
async def test_global_limit_updates_scheduler_without_resuming_task(tmp_path, manager, monkeypatch):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'tasks.db').as_posix()}"
    await init_db(url)
    service = SyncTaskService(get_session_maker(url), owner_device_id="dev", owner_open_id=None)
    monkeypatch.setattr(tasks_api, "service", service)
    monkeypatch.setattr(tasks_api, "runner", SimpleNamespace())
    scope = {
        "mode": "selected", "root": "专项",
        "included": [{"path": "专项/定稿", "kind": "folder"}],
        "max_upload_mib": 40,
        "size_exempt": [{"path": "专项/定稿/图纸.pdf", "kind": "file"}],
    }
    task = await tasks_api.create_task(SyncTaskCreateRequest(
        local_path=str(tmp_path), cloud_folder_token="fld", sync_mode="download_only",
        delete_policy="off", enabled=False, sync_scope=scope,
    ))
    assert not task.enabled and task.sync_scope.model_dump(mode="json") == scope
    assert task.default_max_upload_mib == (await config_api.get_config()).default_max_upload_mib == 256
    for limit in (1, 1048576):
        updated = await config_api.update_config(config_api.ConfigUpdateRequest(default_max_upload_mib=limit))
        assert updated.default_max_upload_mib == manager.reload().default_max_upload_mib == limit
        assert json.loads(manager.config_path.read_text(encoding="utf-8"))["default_max_upload_mib"] == limit
        item, = await service.list_all_tasks()
        assert item.default_max_upload_mib == limit and not item.enabled
        assert item.sync_scope.max_upload_mib == 40
    renamed = await tasks_api.update_task(task.id, SyncTaskUpdateRequest(name="更名"))
    assert renamed.sync_scope == task.sync_scope and not renamed.enabled
    replaced = await tasks_api.update_task(task.id, SyncTaskUpdateRequest(sync_scope={"mode": "selected"}))
    assert not replaced.enabled and replaced.sync_scope.mode == "selected"
    assert not replaced.sync_scope.included and not replaced.sync_scope.size_exempt
    assert replaced.sync_scope.root == "" and replaced.sync_scope.max_upload_mib is None
    cleared = await tasks_api.update_task(task.id, SyncTaskUpdateRequest(sync_scope={}))
    assert cleared.sync_scope.mode == "all" and not cleared.enabled
    assert tasks_api._task_update_requires_restart(SyncTaskUpdateRequest(sync_scope={}))
    assert (await service.get_task(task.id)).sync_scope == cleared.sync_scope


@pytest.mark.asyncio
async def test_bad_persisted_scope_blocks_only_affected_task_and_requires_repair(
    tmp_path, manager, monkeypatch,
):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'bad-scope.db').as_posix()}"
    await init_db(url)
    maker = get_session_maker(url)
    service = SyncTaskService(maker, owner_device_id="dev", owner_open_id=None)
    monkeypatch.setattr(tasks_api, "service", service)
    monkeypatch.setattr(tasks_api, "runner", SimpleNamespace())
    async def create(name):
        return await service.create_task(
            name=name, local_path=str(tmp_path / name), cloud_folder_token=name,
            base_path=None, sync_mode="download_only", delete_policy="off", enabled=True,
        )
    good, bad = await create("good"), await create("bad")
    async with maker() as session:
        (await session.get(SyncTask, good.id)).sync_scope = None  # v17
        await session.commit()
    for raw in ("", "{", "[]", "null", "{}", '{"mode":"all","max_upload_mib":0}'):
        async with maker() as session:
            (await session.get(SyncTask, bad.id)).sync_scope = raw
            await session.commit()
        tasks = {item.id: item for item in await service.list_all_tasks()}
        assert tasks[good.id].enabled and tasks[good.id].sync_scope.mode == "all"
        assert not tasks[bad.id].enabled
        blocked = await tasks_api.get_task(bad.id)
        assert blocked.sync_scope_error and blocked.sync_scope.mode == "selected"
        assert not blocked.sync_scope.included
        with pytest.raises(HTTPException) as e:
            await tasks_api.run_task(bad.id)
        assert e.value.status_code == 409
        with pytest.raises(HTTPException) as e:
            await tasks_api.update_task(bad.id, SyncTaskUpdateRequest(enabled=True))
        assert e.value.status_code == 409
    repaired = await tasks_api.update_task(bad.id, SyncTaskUpdateRequest(sync_scope={"max_upload_mib": 7}))
    assert not repaired.enabled and not repaired.sync_scope_error
    assert repaired.sync_scope.max_upload_mib == 7
    assert not (await service.get_task(bad.id)).enabled
