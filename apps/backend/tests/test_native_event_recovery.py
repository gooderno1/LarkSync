"""Save and wake-up checks for native file mutations."""

import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_native_safety import digest, make_task
from test_sync_runner_upload_new_doc import FakeDriveService, FakeLinkService

from src.core.file_watch import (
    DebounceFilter,
    FileChangeEvent,
    FileEventHandler,
    IgnoreRegistry,
)
from src.core.standby import EventJournal
from src.services.desktop_standby import DesktopStandby
from src.services.drive_service import DriveFile
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_runner import SyncTaskRunner, SyncTaskStatus


def test_non_emitted_notifications_do_not_extend_debounce_forever():
    debounce = DebounceFilter(window_seconds=2)
    assert debounce.should_emit("file", now=0)
    assert not debounce.should_emit("file", now=1.3)
    assert debounce.should_emit("file", now=2.3)


def test_repeated_replacements_are_not_swallowed_by_delete(tmp_path):
    path, temp = str(tmp_path / "原件.md"), str(tmp_path / "editor.tmp")
    events = []
    handler = FileEventHandler(events.append, DebounceFilter(), IgnoreRegistry())
    for _ in range(2):
        handler.on_any_event(FileChangeEvent("deleted", path, None, 0))
        handler.on_any_event(FileChangeEvent("moved", temp, path, 0))
    handler.on_any_event(FileChangeEvent("deleted", path, None, 0))
    handler.on_any_event(FileChangeEvent("created", path, None, 0))
    assert [e.event_type for e in events] == ["deleted", "moved"] * 2 + ["deleted", "created"]


def runner_for(task, path: Path):
    links = FakeLinkService()
    links.links[str(path)] = SyncLinkItem(
        str(path), "file1", "file", task.id, 100, local_hash=digest(b"old"), local_size=3, local_mtime=100
    )
    runner = SyncTaskRunner(link_service=links)
    runner._has_pending_tombstones = AsyncMock(return_value=False)
    runner._persist_run_started = AsyncMock()
    runner._finalize_run_status = AsyncMock()
    runner._record_event = lambda *args: None
    runner._run_upload_paths = AsyncMock(wraps=runner._run_upload_paths)
    runner._prefill_links_from_cloud = AsyncMock()
    runner._enqueue_missing_local_deletes = AsyncMock()
    runner._upload_path = AsyncMock()
    runner._upload_orchestration_service._process_pending_deletes = AsyncMock()
    runner._enqueue_local_delete_tombstone = AsyncMock(return_value=False)
    return runner


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["off", "safe", "strict"])
async def test_replace_survives_journal_even_if_only_delete_was_observed(tmp_path, policy):
    root = tmp_path / "root"
    root.mkdir()
    path = root / "原件.md"
    path.write_bytes(b"new")
    os.utime(path, (100, 100))
    task = make_task(root, delete_policy=policy, last_run_at=time.time())
    runner = runner_for(task, path)
    runner._initial_upload_scanned.add(task.id)
    journal = EventJournal(tmp_path)
    key = (task.account_id, task.id, task.local_path)
    controller = DesktopStandby(
        SimpleNamespace(
            state=SimpleNamespace(sync_runner=runner, sync_scheduler=SimpleNamespace(busy_slots=set()))
        ),
        journal,
    )
    runner._task_meta[task.id] = task
    runner._watchers[task.id] = controller.watcher(task)
    runner.desktop_standby = controller
    try:
        journal.record(key, FileChangeEvent("deleted", str(path), None, 1))
        await controller.drain()
        assert journal.batch(0)
        runner._enqueue_local_delete_tombstone.assert_not_awaited()
        await runner.run_scheduled_upload(task)
        await controller.drain()
        assert runner._run_upload_paths.await_args.args[2] == [path]
        runner._upload_path.assert_awaited_once()
        assert not journal.batch(0)
    finally:
        journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnected", [False, True])
async def test_unmount_between_checks_invalidates_the_previous_scan(tmp_path, reconnected):
    root = tmp_path / "sync"
    root.mkdir()
    path = root / "cloud.md"
    path.write_bytes(b"old")
    task = make_task(root, delete_policy="strict", last_run_at=time.time())
    runner = runner_for(task, path)
    await runner.run_scheduled_upload(task)
    assert task.id in runner._initial_upload_scanned
    offline = tmp_path / "offline"
    root.rename(offline)
    (offline / path.name).write_bytes(b"new")
    if reconnected:
        offline.rename(root)
    await runner._handle_local_event(
        task, FileChangeEvent("deleted", str(root if reconnected else path), None, time.time(), reconnected)
    )
    assert task.id not in runner._initial_upload_scanned
    runner._enqueue_local_delete_tombstone.assert_not_awaited()
    if not reconnected:
        offline.rename(root)
    await runner.run_scheduled_upload(task)
    assert runner._run_upload_paths.await_args.args[2] == [path]


@pytest.mark.asyncio
async def test_missing_root_is_retried_and_cold_scan_respects_replayed_timestamp(tmp_path):
    root = tmp_path / "root"
    task = make_task(root, last_run_at=time.time())
    path = root / "data.md"
    runner = runner_for(task, path)
    await runner.run_scheduled_upload(task)
    assert task.id not in runner._initial_upload_scanned
    root.mkdir()
    path.write_bytes(b"new")
    stamp = time.time()
    runner.queue_local_change(task.id, path, changed_at=stamp)
    await runner.run_scheduled_upload(task)
    assert runner._pending_uploads[task.id][str(path)] == stamp
    runner._run_upload_paths.assert_not_awaited()
    runner._pending_uploads[task.id][str(path)] = 1
    await runner.run_scheduled_upload(task)
    assert runner._run_upload_paths.await_args.args[2] == [path]


@pytest.mark.asyncio
async def test_replacement_during_remote_membership_check_blocks_delete(tmp_path, monkeypatch):
    path = tmp_path / "entry.md"
    task = make_task(tmp_path, delete_policy="strict")
    runner = runner_for(task, path)
    marker = SimpleNamespace(
        id="old",
        source="local",
        local_path=str(path),
        cloud_token="file1",
        cloud_type="file",
        task_id=task.id,
    )
    service = SimpleNamespace(list_pending=AsyncMock(return_value=[marker]), mark_status=AsyncMock())
    runner._delete_sync_service._tombstone_service = service

    runner._link_service.links[str(path)].cloud_mtime = 100
    reader = SimpleNamespace(matches_file=AsyncMock(return_value=True))
    runner._delete_sync_service._downloader = reader
    async def restore(*args, **kwargs):
        assert kwargs.get("links") is runner._link_service
        path.write_bytes(b"new")
        return "root", DriveFile(token="file1",type="file",name=path.name,modified_time="100")

    monkeypatch.setattr("src.services.file_workspace.confirmed_member", restore)
    drive = FakeDriveService([])
    await runner._process_pending_deletes(task=task, status=SyncTaskStatus(task.id), drive_service=drive)
    assert path.read_bytes() == b"new"
    assert not drive.deleted
    assert service.mark_status.await_args.kwargs["status"] == "cancelled"


def test_real_edits_inside_write_silence_are_checked_and_staging_is_ignored(tmp_path):
    path = tmp_path / "final.md"
    stage = tmp_path / ".larksync-stage-x" / path.name
    path.write_bytes(b"new")
    journal = EventJournal(tmp_path)
    key = ("a", "task", str(tmp_path))
    ignore = IgnoreRegistry()
    events = []
    try:
        for target in (path, stage):
            ignore.add(str(target))
            journal.mute(key, str(target), 5)
        change = FileChangeEvent("modified", str(path), None, time.time())
        install = FileChangeEvent("moved", str(stage), str(path), time.time())
        assert not journal.record(key, install)
        assert journal.record(key, change)
        handler = FileEventHandler(events.append, DebounceFilter(), ignore, recheck_writes=True)
        handler.on_any_event(install)
        handler.on_any_event(change)
        assert [e.event_type for e in events] == ["modified"]
    finally:
        journal.close()
