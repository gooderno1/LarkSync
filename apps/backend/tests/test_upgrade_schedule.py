"""Scheduling fairness, interruption before transfer and remote version protection."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from src.core.config import SyncIntervalUnit as Unit
from src.services.sync_scheduler import ScheduleSnapshot, SyncScheduler
from test_legacy_file_bindings import Docs, isolated_links, node, task  # noqa:F401
from test_legacy_review_regressions import complete_drive
from test_upgrade_review_flow import new_runner, pending_file

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("direction", ["upload", "download"])
async def test_cancel_before_body(tmp_path, links, direction):
    w = tmp_path / "w"
    await pending_file(links, w)
    t = task(w, sync_mode="bidirectional")
    runner = new_runner(links, complete_drive([node("id", "A", "docx")]))
    started = asyncio.Event()
    release = asyncio.Event()

    async def pause(*a, **kw):
        started.set()
        await release.wait()

    checks = runner._check_state_service = SimpleNamespace(mark_started=pause, mark_finished=AsyncMock())
    job = asyncio.create_task(getattr(runner, "run_scheduled_" + direction)(t))
    await asyncio.wait_for(started.wait(), timeout=8)
    runner.cancel_task(t.id)
    await asyncio.gather(job, return_exceptions=True)
    state = runner.get_status(t.id)
    latest = await runner._run_service.list_latest_by_tasks([t.id])
    db = getattr(latest.get(t.id), "state", None)
    assert not state.is_running and db != "running" and checks.mark_finished.await_count


@pytest.mark.parametrize("interval", [True, False])
async def test_due_download(tmp_path, links, interval):
    w = tmp_path / "w"
    await pending_file(links, w)
    t = task(w, sync_mode="bidirectional", last_run_at=time.time() - 3600 * 5)
    started = asyncio.Event()
    release = asyncio.Event()
    docs = Docs()

    async def pause(*a, **kw):
        started.set()
        await release.wait()
        return []

    docs.list_blocks = pause
    drive = complete_drive([node("id", "A", "docx")])
    runner = new_runner(links, drive, docs=docs)
    runner._run_download = AsyncMock()
    job = asyncio.create_task(runner.run_scheduled_upload(t))
    await asyncio.wait_for(started.wait(), timeout=8)
    checkpoints = SimpleNamespace(mark_attempt=AsyncMock(), get_last_attempt=AsyncMock(return_value=0))
    scheduler = SyncScheduler(runner, SimpleNamespace(), checkpoint_service=checkpoints)
    scheduler._download_task_meta = {t.id: t}
    scheduler._restored["download"][t.id] = time.time() - 1
    scheduler._snapshot = lambda: ScheduleSnapshot(
        2, Unit.seconds, "01:00", 1, Unit.hours if interval else Unit.days, "01:00"
    )
    slots = []

    async def wait(direction, task_id, due):
        slots.append(int(due - time.time()))
        return len(slots) > 1

    scheduler._wait_slot = wait
    worker = asyncio.create_task(scheduler._run_download_worker(t.id))
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.wait_for(job, timeout=10)
    await asyncio.wait_for(worker, timeout=10)
    assert runner._run_download.await_count or slots[-1] < 10


@pytest.mark.parametrize("mode", ["upload_only", "bidirectional"])
@pytest.mark.parametrize("source", ["watch", "scan"])
@pytest.mark.parametrize("changed", ["mtime", "revision", "both", "none", "not_readable"])
async def test_deleting_bound_document_demands_current_version(tmp_path, links, mode, source, changed):
    root = tmp_path / "w"
    p = await pending_file(links, root)
    t = task(root, sync_mode=mode, delete_policy="strict", last_run_at=time.time())
    drive = complete_drive([node("id", "A", "docx")])
    drive.delete_file = AsyncMock()
    docs = Docs()
    runner = new_runner(links, drive, docs=docs)
    await runner.run_scheduled_upload(t)
    after = await links.get_by_local_path(str(p))
    assert not after.review_pending and after.cloud_revision.endswith("|r=11")
    docs.read_revision = AsyncMock(
        return_value={"mtime": 11, "none": 11, "not_readable": None}.get(changed, 12)
    )
    if changed in {"mtime", "both"}:
        drive.list_files.return_value.files[0].modified_time = "1700001462"
    p.rename(root / "A.bin")
    if source == "watch":
        await runner._handle_local_event(
            t,
            SimpleNamespace(
                event_type="deleted",
                src_path=str(p),
                dest_path=None,
                is_directory=False,
                timestamp=time.time(),
            ),
        )
    else:
        runner._recheck_deletes.add(t.id)
        await runner.run_scheduled_upload(t)
    assert bool(drive.delete_file.await_count) == (changed == "none")
    assert bool(await links.get_by_local_path(str(p))) == (changed != "none")


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("kind", ["file", "docx"])
async def test_delete_guard_checks_content_and_revision_even_at_equal_time(
    tmp_path, links, nested, changed, kind
):
    from src.services.drive_service import DriveFile, DriveFileList
    from src.services.sync_runner_state import SyncTaskStatus
    from test_sync_runner import FakeTombstoneService

    root = tmp_path / "w"
    root.mkdir()
    folder = root / "absent"
    path = (folder if nested else root) / ("A.md" if kind == "docx" else "A.bin")
    claim = "parent" if nested else "root"
    if nested:
        await links.upsert_link(str(folder), "parent", "folder", "task", cloud_parent_token="root")
    await links.upsert_link(
        str(path),
        "target",
        kind,
        "task",
        cloud_parent_token=claim,
        cloud_mtime=1700000000,
        cloud_revision="v|r=11",
        local_size=4,
        local_hash="a" * 64,
    )
    drive = complete_drive([])

    async def children(key, *args, **kwargs):
        item = (
            node("parent", "absent", "folder")
            if nested and key == "root"
            else node("target", "A" if kind == "docx" else "A.bin", kind)
        )
        item.parent_token = key
        return DriveFileList(files=[DriveFile.model_validate(item.model_dump())])

    drive.list_files = children
    drive.delete_file = AsyncMock()
    requests = FakeTombstoneService()
    await requests.create_or_refresh(
        task_id="task",
        local_path=str(folder if nested else path),
        cloud_token="parent" if nested else "target",
        cloud_type="folder" if nested else kind,
        source="local",
        reason="test",
        expire_at=0,
    )
    from src.services.sync_runner import SyncTaskRunner

    docs = Docs()
    docs.read_revision = AsyncMock(return_value=12 if changed else 11)
    downloader = SimpleNamespace(matches_file=AsyncMock(return_value=not changed))
    runner = SyncTaskRunner(
        link_service=links, tombstone_service=requests, docx_service=docs, file_downloader=downloader
    )
    status = SyncTaskStatus("task")
    await runner._process_pending_deletes(
        task=task(root, sync_mode="upload_only", delete_policy="strict"),
        status=status,
        drive_service=drive,
    )
    assert drive.delete_file.await_count == (0 if changed else 1)
    assert bool(await links.get_by_local_path(str(path))) == changed
    if kind == "file":
        downloader.matches_file.assert_awaited_with("target", expected_hash="a" * 64, expected_size=4)
    else:
        docs.read_revision.assert_awaited_with("target")
