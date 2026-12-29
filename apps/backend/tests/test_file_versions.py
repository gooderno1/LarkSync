"""P3: run with synthetic data only. No network, mounted roots or real accounts."""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from src.services.file_versions import FileVersions, VersionChoice
from src.services.file_workspace import FileWorkspace, WorkspaceError
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_task_service import SyncTaskItem
from src.services.transfer_guard import LocalChangeError, history_dir, keep_version

pytestmark = pytest.mark.asyncio
V1, V2, V3 = "9007199254740993123", "9007199254740993124", "9007199254740993125"


def sha(content):
    return hashlib.sha256(content).hexdigest()


class Drive:
    def __init__(self):
        self.data = {V1: b"old text\r\n", V2: b"new text\n"}
        self.current = V2
        self.requests = []
        self.after_write = lambda: None
        self.available = True
        self.deleted = set()
        self.member = True
        self.filename = "example.md"
        self.new_action = 4
        self.uncertain = False
        self.bad_cursor = False

    async def request(self, method, url, **kw):
        return await self.request_with_retry(method, url, **kw)

    async def request_with_retry(self, method, url, **kw):
        self.requests.append((method, url, kw))
        if url.endswith("/files"):
            assert kw["params"]["folder_token"] == "root"
            data = {
                "files": [{"type": "file", "name": self.filename, "token": "bound"}] if self.member else []
            }
        elif url.endswith("/bound/history"):
            if not self.available:
                return httpx.Response(403, json={"code": 1})
            params = kw["params"]
            assert params["only_tag"] and params["page_size"] <= 100
            cursor = params.get("last_edit_time")
            items = [
                {
                    "version": v,
                    "size": len(self.data[v]),
                    "type": self.new_action if v == V3 else 1,
                    "edit_time": str(1700000000000 + i),
                    "is_deleted": v in self.deleted,
                }
                for i, v in reversed(list(enumerate(self.data)))
            ]
            if cursor:
                assert cursor == items[0]["edit_time"]
            data = {"items": items[1:] if cursor else items[:1], "has_more": not cursor}
            if self.bad_cursor:
                data["items"] = []
                data["has_more"] = True
        else:
            assert method == "POST" and url.endswith("/bound/revert")
            assert kw["json"] == {"version": V1}
            self.current = V3
            self.data[V3] = self.data[V1]
            self.after_write()
            if self.uncertain:
                return httpx.Response(502)
            data = {}
        return httpx.Response(200, json={"code": 0, "data": data})

    @asynccontextmanager
    async def stream(self, method, url):
        assert method == "GET" and "/bound/download" in url
        version = url.split("version=")[-1] if "?" in url else self.current
        yield httpx.Response(200, content=self.data[version])


@pytest.fixture
def desk(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "example.md"
    drive = Drive()
    path.write_bytes(drive.data[V2])
    task = SyncTaskItem("task", None, str(root), "root", None, None, "bidirectional", "auto", True, 1, 2)
    link = SyncLinkItem(
        str(path), "bound", "file", task.id, 1, "root", sha(path.read_bytes()), path.stat().st_size
    )
    links = AsyncMock(spec=["get_by_local_path", "upsert_link", "list_by_task"])
    links.get_by_local_path = AsyncMock(return_value=link)
    links.list_by_task = AsyncMock(return_value=[link])
    links.upsert_link = AsyncMock()
    monkeypatch.setattr("src.services.transfer_guard.data_dir", lambda: tmp_path / "private")
    workspace = FileWorkspace(task, links)
    return FileVersions(workspace, drive), workspace, drive, link, path


async def selected(desk, version=V1, source="remote"):
    versions, ws, _, _, _ = desk
    row = (await ws.search("", 0, 20))["items"][0]
    return await ws.resolve(row.path, row.binding), VersionChoice(source=source, version=version)


async def test_restore_cannot_publish_oversized_snapshot(desk):
    versions, ws, cloud, link, path = desk
    ws.task.default_max_upload_mib = 1
    cloud.data[V1] = b"x" * (2**20 + 1)
    bound, choice = await selected(desk)
    with pytest.raises(WorkspaceError, match="上限"):
        await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1]))
    assert not any(method == "POST" for method, *_ in cloud.requests)
    assert path.read_bytes() == cloud.data[V2]


async def test_versions_original_identity_and_pages(desk):
    versions, ws, cloud, link, path = desk
    bound, choice = await selected(desk)
    assert (await ws.search("missing", 0, 20))["items"] == []
    page = await versions.listing(bound)
    assert [v.version for v in page.remote] == [V2] and page.can_restore
    assert (await versions.listing(bound, page.next_cursor)).remote[0].version == V1
    diff = await versions.compare(bound, choice)
    assert diff.current_hash == link.local_hash and diff.selected_hash == sha(cloud.data[V1])
    assert "-old text" in diff.diff and "+new text" in diff.diff
    out = await versions.save_copy(bound, choice, diff.selected_hash)
    assert out.name == path.name and not out.is_relative_to(path.parent)
    assert out.read_bytes() == cloud.data[V1] and cloud.current == V2
    result = await versions.restore(bound, choice, diff.current_hash, diff.selected_hash)
    assert result == V3 and cloud.current == V3
    assert path.read_bytes() == cloud.data[V1]
    assert (history_dir("task", path) / diff.current_hash).read_bytes() == cloud.data[V2]
    kwargs = ws.links.upsert_link.await_args.kwargs
    assert kwargs["cloud_token"] == "bound" and kwargs["cloud_revision"] == V3
    assert kwargs["local_hash"] == sha(path.read_bytes())
    assert len([x for x in cloud.requests if x[0] == "POST"]) == 1


@pytest.mark.parametrize(
    "cause",
    [
        "changed",
        "cloud",
        "binding",
        "different_task",
        "replaced",
        "deleted",
        "not_member",
        "bad_cursor",
        "upload_only",
        "download_only",
        "docx",
        "zero",
    ],
)
async def test_restore_cannot_bypass_confirmation_and_task(desk, cause):
    versions, ws, cloud, link, path = desk
    bound, choice = await selected(desk)
    diff = await versions.compare(bound, choice)
    if cause == "changed":
        path.write_bytes(b"my edits\n")
    if cause == "cloud":
        cloud.data[V2] = b"cloud edit"
    if cause == "binding":
        link.cloud_token = "different"
    if cause == "different_task":
        link.task_id = "other"
    if cause == "replaced":
        cloud.data[V1] = b"other"
    if cause == "deleted":
        cloud.deleted.add(V1)
    if cause == "not_member":
        cloud.member = False
    if cause == "bad_cursor":
        cloud.bad_cursor = True
    if cause in {"upload_only", "download_only"}:
        ws.task.sync_mode = cause
    if cause == "docx":
        link.cloud_type = "docx"
    if cause == "zero":
        cloud.data[V1] = b""
    before = path.read_bytes()
    with pytest.raises((WorkspaceError, LocalChangeError)):
        await versions.restore(bound, choice, diff.current_hash, diff.selected_hash)
    assert not any(x[0] == "POST" for x in cloud.requests)
    assert before == path.read_bytes()
    ws.links.upsert_link.assert_not_called()


@pytest.mark.parametrize("uncertain", [True, False])
async def test_lost_reply_or_edits_during_revert_never_acknowledged(desk, uncertain):
    versions, ws, cloud, link, path = desk
    bound, choice = await selected(desk)
    cloud.uncertain = uncertain
    cloud.after_write = lambda: path.write_bytes(b"concurrent")
    with pytest.raises((WorkspaceError, LocalChangeError)):
        await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1]))
    assert len([x for x in cloud.requests if x[0] == "POST"]) == 1
    assert path.read_bytes() == b"concurrent"
    ws.links.upsert_link.assert_not_called()


@pytest.mark.parametrize("kind", ["file", "docx"])
async def test_local_history_works_offline_even_if_original_disappeared(desk, kind):
    versions, ws, cloud, link, path = desk
    link.cloud_type = kind
    saved = keep_version("task", path, path, link.local_hash)
    path.unlink()
    cloud.available = False
    bound, choice = await selected(desk, link.local_hash, "local")
    listing = await versions.listing(bound)
    assert not listing.remote and listing.local[0].version == link.local_hash
    if kind == "docx":
        assert not cloud.requests
    assert (await versions.compare(bound, choice)).current_hash is None
    out = await versions.save_copy(bound, choice, link.local_hash)
    assert out.read_bytes() == saved.read_bytes()
    saved.write_bytes(b"corrupt")
    with pytest.raises(WorkspaceError):
        await versions.save_copy(bound, choice, link.local_hash)


async def test_reject_escape_stale_root_and_foreign_account(desk):
    _, ws, cloud, link, path = desk
    bound, _ = await selected(desk)
    for relative in ["../example.md", "/example.md", "C:/example.md", "example.md:stream"]:
        with pytest.raises(WorkspaceError):
            await ws.resolve(relative, bound.binding)
    link.account_id = "somebody"
    assert not (await ws.search("", 0, 10))["items"]
    with pytest.raises(WorkspaceError):
        await ws.resolve(path.name, bound.binding)
    assert cloud.requests == []


async def test_revert_never_retried_on_server_error():
    from src.services.feishu_client import FeishuClient

    client = FeishuClient()
    client.request = AsyncMock(return_value=httpx.Response(503))
    await client.request_with_retry("POST", "https://example.test/drive/v1/files/bound/revert")
    assert client.request.await_count == 1


async def test_task_api_binds_selection_and_blocks_overlapping_sync(desk, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI

    from src.api import file_workspace as api
    from src.api import sync_tasks as sync
    from src.core.config import AppConfig, RuntimeProfile

    _, ws, cloud, link, path = desk
    app = FastAPI()
    app.include_router(api.router)
    app.include_router(sync.router)
    monkeypatch.setattr(sync.service, "get_task", AsyncMock(return_value=ws.task))
    monkeypatch.setattr(sync.service, "list_tasks", AsyncMock(return_value=[ws.task]))
    monkeypatch.setattr(sync.runner, "_link_service", ws.links)
    monkeypatch.setattr(api, "FeishuClient", lambda: cloud)
    cloud.close = AsyncMock()
    monkeypatch.setattr(
        sync.ConfigManager,
        "get",
        lambda: SimpleNamespace(config=AppConfig(runtime_profile=RuntimeProfile.live_readonly)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://local.test"
    ) as http:
        prefix = "/sync/tasks/task/files"
        rows = await http.get(prefix)
        assert rows.status_code == 200 and "cloud_token" not in rows.text
        row = rows.json()["items"][0]
        selection = {"path": row["path"], "binding": row["binding"]}
        assert (
            await http.post(prefix + "/versions", json={**selection, "file_token": "unbound"})
        ).status_code == 422
        req = {**selection, "choice": {"source": "remote", "version": V1}}
        response = await http.post(prefix + "/compare", json=req)
        assert response.status_code == 200 and response.json()["current_hash"] == link.local_hash
        payload = {**req, "selected_hash": response.json()["selected_hash"], "current_hash": link.local_hash}
        assert (await http.post(prefix + "/restore", json=payload)).status_code == 403
        with sync.runner.file_operation("task"):
            assert (await http.post(prefix + "/restore", json=payload)).status_code == 409
            assert (await http.post("/sync/tasks/task/reset-links")).status_code == 409
            assert (await http.delete("/sync/tasks/task")).status_code == 409
        assert "task" not in sync.runner._running_tasks
        assert cloud.current == V2
        monkeypatch.setattr(sync.service, "get_task", AsyncMock(return_value=None))
        assert (await http.get(prefix)).status_code == 404


@pytest.mark.parametrize(
    "new", [b"\xff\xff", b"#" * 262145, b"\0\0", b"line\n" * 2001], ids=["invalid", "large", "binary", "many"]
)
async def test_diff_limits_preserve_comparison(desk, new):
    versions, _, cloud, _, _ = desk
    cloud.data[V1] = new
    bound, choice = await selected(desk)
    result = await versions.compare(bound, choice)
    assert result.diff is None and result.selected_hash == sha(new)


@pytest.mark.parametrize("reason", ["readback", "no_history", "unchanged_history"])
async def test_reject_broken_drive_receipt(desk, reason):
    versions, ws, cloud, link, path = desk
    bound, choice = await selected(desk)

    def damage():
        if reason == "readback":
            cloud.data[V3] = b"changed in cloud"
        elif reason == "no_history":
            cloud.available = False
        else:
            cloud.current = V2
            cloud.data.pop(V3)

    cloud.after_write = damage
    with pytest.raises(WorkspaceError, match="未能完整确认"):
        await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1]))
    assert path.read_bytes() == cloud.data[V2]
    ws.links.upsert_link.assert_not_awaited()


async def test_restore_local_preimage_keeps_same_identity(desk, monkeypatch):
    from src.services.file_uploader import FileUploader, UploadResult

    versions, ws, cloud, link, path = desk
    target = sha(cloud.data[V1])
    first = path.with_name("first")
    first.write_bytes(cloud.data[V1])
    keep_version("task", path, first, target)
    bound, choice = await selected(desk, target, "local")

    async def publish(self, source, parent, **kwargs):
        assert (source.name, parent, kwargs["existing_token"]) == (path.name, "root", "bound")
        assert kwargs["expected_hash"] == link.local_hash
        cloud.current = V3
        cloud.data[V3] = source.read_bytes()
        cloud.new_action = 1
        return UploadResult("bound", target, V3)

    monkeypatch.setattr(FileUploader, "publish_snapshot", publish)
    assert await versions.restore(bound, choice, link.local_hash, target) == V3
    assert sha(path.read_bytes()) == target


async def test_no_restore_into_any_task_root(desk):
    versions, ws, cloud, _, path = desk
    ws.roots = (path.parent.parent,)
    bound, choice = await selected(desk)
    with pytest.raises(WorkspaceError, match="重叠"):
        await versions.save_copy(bound, choice, sha(cloud.data[V1]))


async def test_all_account_roots_even_paused_block_both_recovery_modes(desk, tmp_path):
    from src.db.session import get_session_maker, init_db
    from src.services.sync_task_service import SyncTaskService

    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'versions.db').as_posix()}"
    await init_db(db_url)
    service = SyncTaskService(session_maker=get_session_maker(db_url))
    other = SyncTaskService(session_maker=get_session_maker(db_url), account_id="other")
    await other.create_task(
        name=None,
        local_path=str(tmp_path / "private"),
        cloud_folder_token="elsewhere",
        base_path=None,
        sync_mode="upload_only",
        enabled=False,
    )
    versions, ws, cloud, link, path = desk
    ws.roots = await service.local_roots_for_protection()
    assert not await service.list_tasks()
    bound, choice = await selected(desk)
    with pytest.raises(WorkspaceError, match="重叠"):
        await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1]))
    with pytest.raises(WorkspaceError, match="重叠"):
        await versions.save_copy(bound, choice, sha(cloud.data[V1]))
    assert not history_dir(ws.task.id, path).exists()
    assert cloud.current == V2


async def test_history_tree_never_becomes_sync_input(desk, monkeypatch):
    from src.core import paths
    from src.core.sync_path_policy import should_ignore_sync_path
    from src.services.sync_path_mode import allows_resource_upload

    versions, ws, cloud, link, path = desk
    monkeypatch.setattr(paths, "data_dir", lambda: path.parent / "private")
    private = path.parent / "private" / "history" / "nested" / "draft.md"
    private.parent.mkdir(parents=True)
    private.write_bytes(b"protected")
    assert should_ignore_sync_path(task_root=path.parent, path=private, ignore_hidden_cache_paths=False)
    assert not allows_resource_upload(private, ws.task)


@pytest.mark.parametrize("when", ["before", "after"])
async def test_object_moved_during_download_cannot_be_confirmed(desk, when):
    versions, ws, cloud, link, path = desk
    bound, choice = await selected(desk)
    matches = versions.downloader.matches_file

    async def move(*args, **kwargs):
        result = await matches(*args, **kwargs)
        if (cloud.current == V2) == (when == "before"):
            cloud.member = False
        return result

    versions.downloader.matches_file = move
    with pytest.raises(WorkspaceError):
        await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1]))
    if when == "before":
        assert cloud.current == V2
    assert path.read_bytes() == cloud.data[V2]
    ws.links.upsert_link.assert_not_awaited()


async def test_restore_uses_confirmed_server_time_or_forces_next_check(desk):
    versions, ws, cloud, link, path = desk
    bound, choice = await selected(desk)
    await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1]))
    assert ws.links.upsert_link.await_args.kwargs["cloud_mtime"] in {0, 1700000000.002}


@pytest.mark.parametrize("reason", ["rename", "old_head", "incorrect_action"])
async def test_reject_renamed_remote_and_false_receipts(desk, reason):
    versions, ws, cloud, link, path = desk
    bound, choice = await selected(desk)
    if reason == "rename":
        cloud.filename = "different.md"
    if reason == "incorrect_action":
        cloud.new_action = 3
    if reason == "old_head":
        original = versions.page

        async def stale(bound, cursor=None):
            result = await original(bound, cursor)
            if cloud.current == V3:
                result.remote[0].version = V1
                result.remote[0].edited_at -= 1000
            return result

        versions.page = stale
    with pytest.raises(WorkspaceError):
        await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1]))
    if reason == "rename":
        assert cloud.current == V2
    assert path.read_bytes() == cloud.data[V2]
    ws.links.upsert_link.assert_not_awaited()


async def test_multipart_rechecks_before_finishing(tmp_path):
    from test_file_uploader import FakeClient

    from src.services.file_uploader import FileUploader

    path = tmp_path / "test.zip"
    path.write_bytes(b"12345")
    client = FakeClient([{"data": {"upload_id": "upload", "block_size": 3, "block_num": 2}}, {}, {}])

    async def recheck():
        if client.requests:
            raise WorkspaceError("moved")

    with pytest.raises(WorkspaceError, match="moved"):
        await FileUploader(client=client, simple_upload_limit=3, before_commit=recheck).upload_file(
            path, "folder", existing_token="old", record_db=False
        )
    assert len(client.requests) == 3 and not any(req[1].endswith("upload_finish") for req in client.requests)


@pytest.mark.parametrize("mode", ["pause", "restart", "finalizer_failure"])
async def test_running_download_can_only_release_its_own_task_slot(desk, monkeypatch, mode):
    import asyncio

    from src.services.sync_runner import SyncTaskRunner

    _, ws, _, _, _ = desk
    task = ws.task
    runner = SyncTaskRunner()
    blocked = asyncio.Event()
    resume = asyncio.Event()

    async def wait_for_user_edit(*args, **kwargs):
        blocked.set()
        await resume.wait()

    for attr in ("_run_additive_reconciliation_if_needed", "_persist_run_started", "_finalize_run_status"):
        monkeypatch.setattr(runner, attr, AsyncMock())
    if mode == "finalizer_failure":
        runner._finalize_run_status.side_effect = OSError("disk")
    monkeypatch.setattr(runner, "_check_state_service", None)
    monkeypatch.setattr(runner, "_run_download", wait_for_user_edit)
    monkeypatch.setattr(runner, "_record_event", lambda *a, **kw: None)
    monkeypatch.setattr(runner, "_stop_watcher", lambda *a, **kw: None)
    starts = []
    monkeypatch.setattr(runner, "start_task", lambda new: starts.append(new))
    running = asyncio.create_task(runner.run_scheduled_download(task))
    await asyncio.wait_for(blocked.wait(), 2)
    try:
        if mode == "restart":
            runner.restart_task(task)
        elif mode == "pause":
            runner.cancel_task(task.id)
        with pytest.raises(WorkspaceError):
            with runner.file_operation(task.id):
                pytest.fail("旧任务仍在运行")
        assert starts == []
    finally:
        resume.set()
        if mode == "finalizer_failure":
            with pytest.raises(OSError):
                await running
        else:
            await running
    assert starts == ([task] if mode == "restart" else [])
    with runner.file_operation(task.id):
        assert task.id in runner._running_tasks
        runner.cancel_task(task.id)
        assert task.id in runner._running_tasks
    assert task.id not in runner._running_tasks


@pytest.mark.parametrize("move", [False, True])
async def test_retry_rechecks_current_name_after_throttle(desk, monkeypatch, move):
    from src.services.feishu_client import FeishuClient

    versions, ws, cloud, link, path = desk
    bound, choice = await selected(desk)
    client = FeishuClient()
    attempts = []

    async def send(method, url, **kwargs):
        if method == "POST":
            attempts.append(cloud.filename)
            if len(attempts) == 1:
                return httpx.Response(429)
        return await cloud.request(method, url, **kwargs)

    async def backoff(*args):
        if move:
            cloud.filename = "renamed.md"

    monkeypatch.setattr(client, "request", send)
    monkeypatch.setattr(client, "_sleep_backoff", backoff)
    monkeypatch.setattr(versions, "client", client)
    if move:
        with pytest.raises(WorkspaceError):
            await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1]))
        assert cloud.current == V2 and attempts == [path.name]
    else:
        assert await versions.restore(bound, choice, link.local_hash, sha(cloud.data[V1])) == V3
        assert attempts == [path.name, path.name]
