from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.file_watch import FileChangeEvent
from src.core.standby import EventJournal
from src.services.sync_scheduler import SyncScheduler, advance_idle_upload


def change(root: Path, name: str) -> FileChangeEvent:
    return FileChangeEvent("created", str(root / name), None, time.time())


def test_journal_persist_ack_and_silence(tmp_path):
    q = EventJournal(tmp_path)
    key = ("a", "t", str(tmp_path))
    q.mute(key, str(tmp_path / "cloud.md"), 5)
    assert not q.record(key, change(tmp_path, "cloud.md"))
    assert q.record(key, change(tmp_path, "local.md"))
    assert q.record(("b", "t", str(tmp_path)), change(tmp_path, "cloud.md"))
    q.close()
    reopened = EventJournal(tmp_path)
    first, second = reopened.batch(0)
    assert first[1] == key and first[2].src_path.endswith("local.md")
    reopened.ack(key, first[0])
    assert reopened.batch(0) == [second]
    reopened.close()


def test_slot_deadlines_stay_on_original_cadence():
    assert advance_idle_upload(100, 60, 96) == (100, 0)
    assert advance_idle_upload(100, 60, 275) == (280, 3)
    # 文件在到期前发生变化，冷启动越过到期点也必须立即补跑。
    assert advance_idle_upload(100, 60, 99) == (100, 0)
    assert advance_idle_upload(100, 60, 100) == (100, 0)


@pytest.mark.asyncio
async def test_worker_resumes_without_grace_or_stagger():
    task = SimpleNamespace(id="t", account_id="a", sync_mode="download_only", enabled=True,
                           path_sync_rules=[], created_at=0, last_run_at=None)
    done = asyncio.Event()
    class Runner:
        async def run_scheduled_download(self, item):
            assert item == task
            done.set()

    class Tasks:
        async def list_all_tasks(self):
            return [task]

    class Checkpoints:
        async def mark_attempt(self, *args):
            pass

        async def get_last_attempt(self, *args):
            raise AssertionError("唤醒应直接沿用原到期时间")

    scheduler = SyncScheduler(Runner(), Tasks(), checkpoint_service=Checkpoints())
    due = time.time() + 0.3
    scheduler.restore_deadlines({"download": {"t": due}, "upload": {}})
    await scheduler.start()
    try:
        await asyncio.wait_for(done.wait(), timeout=1.5)
        assert time.time() >= due - 0.01
    finally:
        await scheduler.stop()



@pytest.mark.asyncio
async def test_mapping_failure_keeps_ready_changes_for_next_attempt(tmp_path):
    from unittest.mock import AsyncMock
    from src.services.sync_runner import SyncTaskRunner
    from test_sync_path_mode import make_task

    task = make_task(tmp_path)
    runner = SyncTaskRunner()
    runner._scan_for_unlinked_files = AsyncMock(side_effect=OSError("unavailable"))
    with pytest.raises(OSError):
        await runner.run_scheduled_upload(task)
    assert task.id not in runner._initial_upload_scanned
    runner._initial_upload_scanned.add(task.id)
    runner._has_pending_tombstones = AsyncMock(return_value=False)
    runner._filter_unchanged_ready_paths = AsyncMock(side_effect=OSError("unavailable"))
    path = tmp_path / "edit.md"
    runner.queue_local_change(task.id, path, changed_at=1)
    with pytest.raises(OSError):
        await runner.run_scheduled_upload(task)
    assert runner._pending_uploads[task.id][str(path)] == 1


def test_temporary_download_is_not_a_user_rename(tmp_path):
    from src.core.file_watch import FileEventHandler, DebounceFilter, IgnoreRegistry

    seen = []
    handler = FileEventHandler(seen.append, DebounceFilter(), IgnoreRegistry())
    for source in (".larksync-abcd.part", "user.part"):
        handler.on_any_event(SimpleNamespace(event_type="moved", src_path=str(tmp_path / source),
                                             dest_path=str(tmp_path / "final.md")))
    assert len(seen) == 1 and Path(seen[0].src_path).name == "user.part"



@pytest.mark.asyncio
async def test_unfinished_move_and_delete_replay_keep_their_account(tmp_path):
    from unittest.mock import AsyncMock
    from src.services.desktop_standby import DesktopStandby
    from test_sync_path_mode import make_task

    task = make_task(tmp_path)
    key = (task.account_id, task.id, task.local_path)
    app = SimpleNamespace(state=SimpleNamespace(
        sync_runner=SimpleNamespace(_watchers={}, _task_meta={task.id: task}, _running_tasks=set(),
                                    _pending_uploads={}, _recheck_deletes=set(),
                                    _handle_local_event_in_account=AsyncMock()),
        sync_scheduler=SimpleNamespace(busy_slots=set()),
    ))
    journal = EventJournal(tmp_path)
    try:
        runner = app.state.sync_runner
        standby = DesktopStandby(app, journal)
        runner._watchers[task.id] = standby.watcher(task)
        runner._pending_uploads[task.id] = {"new.md": time.time()}
        now = time.time()
        moved = FileChangeEvent("moved", "old.md", "new.md", now)
        deleted = FileChangeEvent("deleted", "gone.md", None, now)
        journal.record(key, moved)
        journal.record(key, deleted)
        journal.record(("different", task.id, task.local_path), change(tmp_path, "other.md"))
        await standby.drain()
        assert len(journal.batch(0)) == 3
        runner._handle_local_event_in_account.reset_mock()
        recovered = DesktopStandby(app, journal)
        await recovered.drain()
        assert [c.args for c in runner._handle_local_event_in_account.await_args_list] == [
            (task, moved), (task, deleted)]
        runner._pending_uploads.clear()
        app.state.sync_scheduler.busy_slots.add(("upload", task.id))
        await recovered.drain()
        assert len(journal.batch(0)) == 3
        app.state.sync_scheduler.busy_slots.clear()
        runner._recheck_deletes.add(task.id)
        await recovered.drain()
        assert len(journal.batch(0)) == 3
        runner._recheck_deletes.clear()
        await recovered.drain()
        assert journal.batch(0) == []
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_wakeup_advances_only_empty_slots_before_the_first_event(tmp_path):
    from unittest.mock import AsyncMock, Mock
    from src.services.desktop_standby import DesktopStandby
    journal = EventJournal(tmp_path)
    try:
        deadlines = {"upload": {"a": 100, "b": 101}, "download": {"c": 130}}
        journal.put("resume", {"deadlines": deadlines, "scanned": ["a", "b"],
                               "must_run": ["b"], "interval": 60})
        journal.record(("account", "a", "root"), FileChangeEvent("created", "x", None, 210))
        scheduler = SimpleNamespace(restore_deadlines=Mock(), record_idle_checks=AsyncMock())
        runner = SimpleNamespace(_initial_upload_scanned=set())
        app = SimpleNamespace(state=SimpleNamespace(sync_runner=runner, sync_scheduler=scheduler))
        worker = DesktopStandby(app, journal)
        await worker.prepare()
        scheduler.record_idle_checks.assert_awaited_once_with("a", 160, 2)
        scheduler.restore_deadlines.assert_called_once_with(
            {"upload": {"a": 220, "b": 101}, "download": {"c": 130}})
        assert runner._initial_upload_scanned == {"a", "b"}
    finally:
        journal.close()


def test_park_cancel_and_accept_are_exclusive(tmp_path):
    journal = EventJournal(tmp_path)
    try:
        journal.put("park", "first")
        assert journal.claim("park", "first", None)
        assert not journal.claim("park", "first", {"wake_at": 10})
        journal.put("park", "second")
        assert journal.claim("park", "second", {"wake_at": 11})
        assert not journal.claim("park", "second", None)
    finally:
        journal.close()



def test_ignored_changes_do_not_wake_but_moves_out_of_scope_are_preserved(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    from apps.tray.standby import StandbyBackend

    key = ("a", "t", str(tmp_path))
    parent = StandbyBackend(lambda: False)
    parent._journal = EventJournal(tmp_path)
    try:
        parent._plan = {"wake_at": time.time() + 60, "ignore_hidden": True,
                        "ignored": {"t": ["cache"]}}
        for path in ("assets/x.png", "cache/temporary.txt", ".obsidian/workspace.json", "part.tmp"):
            parent._record(key, change(tmp_path, path))
        assert not parent._wake.is_set()
        parent._record(key, FileChangeEvent("moved", str(tmp_path / "old.txt"),
                                           str(tmp_path / "cache/old.txt"), time.time()))
        assert parent._wake.is_set()
        assert len(parent.journal.batch(0)) == 1
    finally:
        parent.journal.close()


def test_worker_deadline_reserved_during_reconciliation():
    scheduler = SyncScheduler(SimpleNamespace(), SimpleNamespace(), checkpoint_service=SimpleNamespace())
    scheduler._upload_task_meta = {"enabled": object()}
    assert scheduler.idle_deadlines() is None


@pytest.mark.asyncio
async def test_shutdown_allows_jobs_to_unregister_during_cleanup():
    from src.services.sync_runner import SyncTaskRunner
    runner = SyncTaskRunner()
    finalized = []

    async def job(task_id):
        try:
            await asyncio.Event().wait()
        finally:
            runner._tasks.pop(task_id)
            finalized.append(task_id)

    jobs = {key: asyncio.create_task(job(key)) for key in ("first", "second")}
    runner._tasks.update(jobs)
    await asyncio.sleep(0)
    await runner.close()
    assert sorted(finalized) == ["first", "second"]
    assert not runner._tasks
