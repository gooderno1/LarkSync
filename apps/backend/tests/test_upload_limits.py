"""Replay only confirmed capacity refusals. A missing acknowledgement is not a refusal."""

import json
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.core.account_context import account_scope
from src.db.models import SyncRun, SyncRunEvent
from src.db.session import get_session_maker, init_db
from src.services.drive_service import DriveFile, DriveFileList
from src.services.file_uploader import FileUploadError, FileUploader, UploadResult
from src.services.sync_link_service import SyncLinkService
from src.services.sync_runner import SyncTaskRunner, SyncTaskStatus
from src.services.transfer_guard import CreationGuard, publish_mirror
from test_native_safety import make_task
from test_sync_runner_upload_new_doc import FakeDriveService, FakeLinkService

pytestmark = pytest.mark.asyncio


def response(status, payload):
    request = httpx.Request("POST", "https://example.invalid")
    return httpx.Response(status, json=payload, request=request)


def fake_upload(payload, http=400, *, limit=100):
    client = SimpleNamespace(request_with_retry=AsyncMock(return_value=response(http, payload)))
    return FileUploader(client=client, simple_upload_limit=limit)


def runner_for(links):
    runner = SyncTaskRunner(link_service=links)
    runner._record_event = lambda status, event, task=None: status.record_event(event)
    return runner


@pytest.mark.parametrize("code,limit", [(1061101, 100), (1061101, 1), (1061043, 1)])
async def test_definite_rejection_can_be_retried_and_keeps_current_bytes(tmp_path, monkeypatch, code, limit):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    path = tmp_path / "test.bin"
    path.write_bytes(b"before")
    task = make_task(tmp_path)
    status = SyncTaskStatus("sync")
    links = FakeLinkService()
    runner = runner_for(links)
    drive = FakeDriveService([])
    uploader = fake_upload({"code": code, "msg": "refused"}, limit=limit)
    with pytest.raises(FileUploadError, match=str(code)):
        await runner._upload_file(task, status, path, uploader, drive)
    assert not CreationGuard("sync", path, "file").path.exists()
    assert not links.links and not status.completed_files
    path.write_bytes(b"latest")
    sender = SimpleNamespace(publish_snapshot=AsyncMock(return_value=UploadResult("new", sha256(b"latest").hexdigest())))
    await runner_for(links)._upload_file(task, status, path, sender, drive)
    sender.publish_snapshot.assert_awaited_once()
    assert links.links[str(path)].local_hash == sha256(b"latest").hexdigest()


@pytest.mark.parametrize("fault", [
    "timeout", "gateway", "text_only", "unexpected_code", "token", "malformed", "readback",
    "nested_receipt", "bad_msg", "duplicate_keys",
])
async def test_unconfirmed_create_survives_restarts(tmp_path, monkeypatch, fault):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "data"))
    path = tmp_path / "sample.md"
    path.write_bytes(b"sample")
    drive = FakeDriveService([])
    task = make_task(tmp_path)
    status = SyncTaskStatus("sync")
    links = FakeLinkService()
    payload = {"code": 1061101, "msg": "quota"}
    if fault == "text_only":
        payload = {"msg": "quota 1061101"}
    if fault == "unexpected_code":
        payload["code"] = 12345
    if fault == "token":
        payload["data"] = {"file_token": "created"}
    if fault == "nested_receipt":
        payload["error"] = {"info": [{"file_token": "created"}]}
    if fault == "bad_msg":
        payload["msg"] = {"unexpected": True}
    if fault == "malformed":
        payload["code"] = "1061101"
    uploader = fake_upload(payload, 503 if fault == "gateway" else 400)
    if fault == "duplicate_keys":
        uploader._client.request_with_retry.return_value = httpx.Response(
            400, content=b'{"code":0,"code":1061101}', request=httpx.Request("POST", "https://example.invalid"),
        )
    if fault == "timeout":
        uploader._client.request_with_retry.side_effect = TimeoutError("http=400 code=1061101")
    if fault == "readback":
        uploader.publish_snapshot = AsyncMock(side_effect=FileUploadError("1061101 readback"))
    with pytest.raises((FileUploadError, TimeoutError)):
        await runner_for(links)._upload_file(task, status, path, uploader, drive)
    guard = CreationGuard("sync", path, "file")
    assert guard.path.exists()
    before = guard.path.read_bytes()
    sender = SimpleNamespace(publish_snapshot=AsyncMock())
    with pytest.raises(RuntimeError, match="阻止重复创建"):
        await runner_for(links)._upload_file(task, status, path, sender, drive, force=True)
    sender.publish_snapshot.assert_not_awaited()
    assert guard.path.read_bytes() == before and not links.links


@pytest.mark.parametrize("fault", [
    None, "new_bytes", "size", "truncated", "foreign", "wrong_task", "wrong_path", "wrong_run", "past", "late",
    "success", "another_error", "same_name", "incomplete", "bad_marker", "new_intent", "mixed", "bad_http",
    "late_success", "late_ambiguous", "later_guard", "alias",
])
async def test_only_historical_scoped_refusals_are_rearmed(tmp_path, monkeypatch, fault):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    url = f"sqlite+aiosqlite:///{(tmp_path/'audit.db').as_posix()}"
    await init_db(url)
    maker = get_session_maker(url)
    task = make_task(tmp_path, account_id="scope")
    path = tmp_path / "same.bin"
    path.write_bytes(b"modified" if fault == "new_bytes" else b"old")
    status = SyncTaskStatus("sync")
    sender = SimpleNamespace(publish_snapshot=AsyncMock(return_value=UploadResult("new", sha256(path.read_bytes()).hexdigest())))
    with account_scope("scope"):
        guard = CreationGuard(task.id, path, "file")
        guard.path.parent.mkdir(parents=True, exist_ok=True)
        old = sha256(b"old").hexdigest()
        if fault == "new_intent":
            guard.begin(old)
        else:
            guard.path.write_text(old if fault != "bad_marker" else "", encoding="ascii")
        before = guard.path.read_bytes()
        stamp = guard.path.stat().st_mtime
        code = 1061043 if fault == "size" else 1061101
        text = "上传文件请求失败 (http=400): " + json.dumps({"code": code, "msg": "rejected", "error": {}})
        if fault == "truncated":
            text = text[:-2]
        if fault == "bad_http":
            text = text.replace("http=400", "http=503")
        async with maker() as session:
            run = SyncRun(
                run_id="run", task_id="sync", account_id="other" if fault == "wrong_run" else "scope",
                state="failed", started_at=stamp-1, finished_at=stamp+200, created_at=stamp-1, updated_at=stamp+200,
                trigger_source="scheduled_upload",
            )
            session.add(run)
            for i in range(1 + int(fault in {"success", "another_error"})):
                session.add(SyncRunEvent(
                    id=f"event-{i}", task_id="other" if fault == "wrong_task" else "sync",
                    account_id="other" if fault == "foreign" else "scope",
                    path=str(path) + (".old" if fault == "wrong_path" else ""), run_id="run",
                    message=text if not i and fault != "mixed" else "timeout after commit",
                    status="uploaded" if i and fault == "success" else "failed",
                    timestamp=stamp + {"past": -1, "late": 160}.get(fault, 1) + i, created_at=stamp+2,
                ))
            if fault in {"late_success", "late_ambiguous", "later_guard"}:
                session.add(SyncRunEvent(
                    id="second", task_id=task.id, account_id="scope", path=str(path), run_id="run",
                    message="上次创建结果未核对，已阻止重复创建，请检查云端文件与同步关系" if fault == "later_guard" else "later",
                    status="uploaded" if fault == "late_success" else "failed",
                    timestamp=stamp + 95, created_at=stamp + 95,
                ))
            await session.commit()
        existing = [DriveFile(name=path.name.upper(), type="file", token="else")] if fault == "same_name" else []
        if fault == "alias":
            existing = [DriveFile(name="same.bin ", type="file", token="alias")]
        drive = FakeDriveService([DriveFileList(files=existing, has_more=fault == "incomplete")])
        links = SyncLinkService(maker)
        runner = runner_for(links)
        if fault in {None, "new_bytes", "size", "later_guard"}:
            await runner._upload_file(task, status, path, sender, drive)
            assert not guard.path.exists()
            assert (await links.get_by_local_path(str(path))).local_hash == sha256(path.read_bytes()).hexdigest()
            sender.publish_snapshot.assert_awaited_once()
        else:
            with pytest.raises(RuntimeError):
                await runner._upload_file(task, status, path, sender, drive)
            assert guard.path.read_bytes() == before
            assert await links.get_by_local_path(str(path)) is None
            sender.publish_snapshot.assert_not_awaited()


async def test_mirror_rejection_only_releases_this_intent(tmp_path, monkeypatch):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "data"))
    path = tmp_path / "note.md"
    path.write_bytes(b"abc")
    uploading = fake_upload({"code": 1061101, "msg": "rejected"})
    with pytest.raises(FileUploadError, match="1061101"):
        await publish_mirror("sync", path, uploading, "parent", [])
    assert not CreationGuard("sync", path, "mirror").path.exists()
    with pytest.raises(FileUploadError):
        await publish_mirror("sync", path, fake_upload({"code": 1061101}, 502), "parent", [])
    assert CreationGuard("sync", path, "mirror").path.exists()


async def test_quota_stops_at_one_file_keeps_queue_and_newer_changes(tmp_path):
    from src.services.sync_upload_orchestration_service import UploadRuntimeServices
    from src.services.file_uploader import UploadRejected

    task = make_task(tmp_path, account_id="account1", last_run_at=1)
    status = SyncTaskStatus("sync", trigger_source="scheduled_upload")
    runner = runner_for(FakeLinkService())
    service = runner._upload_orchestration_service
    entries = [tmp_path / f"{k}.bin" for k in range(3)]
    for p in entries:
        p.write_bytes(b"file")
        runner.queue_local_change(task.id, p, 1)
    waiting = runner._pending_uploads[task.id]

    def claim(path):
        del waiting[str(path)]
        return True

    async def refuse(*args, **kwargs):
        runner.queue_local_change(task.id, entries[0], 100)
        raise UploadRejected(1061101)

    runner._upload_path = AsyncMock(side_effect=refuse)
    runner._enqueue_missing_local_deletes = AsyncMock()
    runner._process_pending_deletes = AsyncMock()
    await service.run_upload_paths(
        task=task, status=status, paths=entries, claim=claim,
        runtime=UploadRuntimeServices(None, None, None, None, []),
    )
    assert runner._upload_path.await_count == 1
    assert waiting == {str(entries[0]): 100, str(entries[1]): 1, str(entries[2]): 1}
    assert status.failed_files == 1
    assert service.quota_blocked("account1") and not service.quota_blocked("account2")
    runner._process_pending_deletes.assert_not_awaited()

    runner._initial_upload_scanned.add(task.id)
    runner._has_pending_tombstones = AsyncMock(return_value=False)
    runner._run_upload_paths = AsyncMock()
    runner._check_state_service = AsyncMock()
    await runner.run_scheduled_upload(task)
    runner._run_upload_paths.assert_not_awaited()
    runner._check_state_service.mark_finished.assert_not_awaited()
    assert len(waiting) == 3


async def test_one_oversize_does_not_hold_other_files(tmp_path):
    from src.services.sync_upload_orchestration_service import UploadRuntimeServices
    from src.services.file_uploader import UploadRejected

    task = make_task(tmp_path)
    status = SyncTaskStatus("sync", trigger_source="scheduled_upload")
    runner = runner_for(FakeLinkService())
    runner._upload_path = AsyncMock(side_effect=[UploadRejected(1061043), None])
    service = runner._upload_orchestration_service
    await service.run_upload_paths(
        task=task, status=status, paths=[tmp_path/"large.bin", tmp_path/"small.bin"],
        runtime=UploadRuntimeServices(None, None, None, None, []), allow_deletes=False,
    )
    assert runner._upload_path.await_count == 2
    assert status.failed_files == 1 and not service.quota_blocked(task.account_id)
    assert not runner._pending_uploads


async def test_quota_delay_grows_and_one_manual_success_resets_it(tmp_path):
    from src.services.sync_upload_orchestration_service import UploadRuntimeServices
    from src.services.file_uploader import UploadRejected
    from src.services.upload_limits import QuotaDelay

    delay = QuotaDelay()
    for seconds in [300, 600, 1200, 1800, 1800]:
        delay.reject(100)
        assert delay.until == 100 + seconds
    runner = runner_for(FakeLinkService())
    task = make_task(tmp_path)
    service = runner._upload_orchestration_service
    status = SyncTaskStatus("sync", trigger_source="scheduled_upload")
    runner._upload_path = AsyncMock(side_effect=UploadRejected(1061101))
    runtime = UploadRuntimeServices(None, None, None, None, [])
    path = tmp_path / "item.bin"
    await service.run_upload_paths(task=task, status=status, paths=[path], runtime=runtime, allow_deletes=False)
    assert str(path) in runner._pending_uploads[task.id] and service.quota_blocked(task.account_id)

    async def successful(*args, **kwargs):
        args[1].completed_files += 1

    runner._upload_path = successful
    manual = SyncTaskStatus("sync", trigger_source="manual")
    await service.run_upload_paths(task=task, status=manual, paths=[path], runtime=runtime, allow_deletes=False)
    assert not service.quota_blocked(task.account_id) and manual.completed_files == 1


async def test_capacity_refusal_in_additive_pass_cannot_launch_another_upload_or_delete(tmp_path):
    from src.services.file_uploader import UploadRejected
    from src.services.sync_upload_orchestration_service import UploadRuntimeServices

    task = make_task(tmp_path, sync_mode="bidirectional", last_run_at=None)
    path = tmp_path / "item.bin"
    path.write_bytes(b"file")
    runner = runner_for(FakeLinkService())
    runner._task_service = SimpleNamespace(get_task=AsyncMock(return_value=task))
    runner._run_download = AsyncMock()
    runner._run_upload = AsyncMock()
    runner._iter_local_files = lambda _: [path]
    runner._mark_task_run = AsyncMock()
    runner._flush_pending_events_now = AsyncMock()
    runner._persist_run_finished = AsyncMock()
    runner._upload_path = AsyncMock(side_effect=UploadRejected(1061101))

    async def dispatch(task, status, paths, **kwargs):
        await runner._upload_orchestration_service.run_upload_paths(
            task=task, status=status, paths=paths,
            runtime=UploadRuntimeServices(None, None, None, None, []), **kwargs,
        )

    runner._run_upload_paths = dispatch
    status = SyncTaskStatus(task.id, trigger_source="manual")
    runner._statuses[task.id] = status
    await runner.run_task(task)
    assert status.failed_files == 1
    runner._upload_path.assert_awaited_once()
    runner._run_upload.assert_not_awaited()
    runner._run_download.assert_awaited_once_with(task, status, allow_deletes=False)
    runner._mark_task_run.assert_not_awaited()
    assert str(path) in runner._pending_uploads[task.id]
    assert not any(e.status == "reconcile_finished" for e in status.last_files)

    # A scheduled download during backoff can fetch data but must not consume the
    # initial no-delete pass or attempt an upload from the download timer.
    runner._run_download.reset_mock()
    await runner.run_scheduled_download(task)
    runner._run_download.assert_awaited_once_with(task, status, allow_deletes=False)
    runner._upload_path.assert_awaited_once()
    runner._mark_task_run.assert_not_awaited()
    assert any(e.status == "quota_deferred" for e in status.last_files)
