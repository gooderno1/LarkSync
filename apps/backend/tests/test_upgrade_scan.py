from __future__ import annotations

import asyncio
import os
import threading
from unittest.mock import AsyncMock

import pytest
from src.services import sync_runner
from src.services.sync_runner import SyncTaskRunner
from src.services.transfer_guard import fingerprint
from test_legacy_file_bindings import isolated_links, task  # noqa: F401

pytestmark = pytest.mark.asyncio


async def mapped(root, links, name, *, pending=False):
    root.mkdir(exist_ok=True)
    path = root / name
    path.write_bytes(b"data")
    os.utime(path, (100, 100))
    await links.upsert_link(
        str(path),
        name,
        "docx" if pending else "file",
        "task",
        local_hash=fingerprint(path),
        local_mtime=100,
        local_size=4,
        review_pending=pending,
    )
    return path


async def test_recent_edit_preflight_uses_only_selected_rows(tmp_path, links, monkeypatch):
    root = tmp_path / "work"
    path = await mapped(root, links, "A.txt")
    t = task(root, sync_mode="upload_only")
    runner = SyncTaskRunner(link_service=links)

    async def never(*args, **kwargs):
        raise AssertionError("single exact match may not scan the task")
        yield

    monkeypatch.setattr(links, "iter_local_signatures", never)
    assert not await runner._filter_unchanged_ready_paths(t, [path])
    path.write_bytes(b"edit")
    os.utime(path, (100, 100))
    assert await runner._filter_unchanged_ready_paths(t, [path]) == [path]


async def test_startup_returns_before_bulk_reads_and_still_finds_same_stat_edits(
    tmp_path, links, monkeypatch
):
    root = tmp_path / "work"
    paths = [await mapped(root, links, f"f{i}.txt") for i in range(15)]
    pending = await mapped(root, links, "old.md", pending=True)
    new = root / "new.txt"
    new.write_bytes(b"new file")
    for path in paths:
        path.write_bytes(b"edit")
        os.utime(path, (100, 100))
    monkeypatch.setattr(sync_runner, "STARTUP_HASH_FILES", 2, raising=False)
    runner = SyncTaskRunner(link_service=links)
    t = task(root, sync_mode="upload_only")
    calls = []
    release = threading.Event()

    def observed(path):
        calls.append(path)
        assert path != pending, "pending docx is verified by the independent review queue"
        if len(calls) > 2:
            assert release.wait(2), "foreground waited on the deferred reads"
        return fingerprint(path)

    monkeypatch.setattr(sync_runner, "fingerprint", observed)
    try:
        assert await runner._scan_for_unlinked_files(t) == 3
        assert str(new) in runner._pending_uploads[t.id]
        assert runner._startup_audits[t.id]
        assert len(runner._pending_uploads[t.id]) == 3
        # Never overwrite a live watcher timestamp with an offline observation.
        old = next(p for p in paths if str(p) not in runner._pending_uploads[t.id])
        runner.queue_local_change(t.id, old, changed_at=123.0)
        release.set()
        await runner._startup_audits[t.id]
        assert len(calls) == len(paths) and set(calls) == set(paths)
        assert set(runner._pending_uploads[t.id]) == {str(p) for p in paths + [new]}
        assert runner._pending_uploads[t.id][str(old)] == 123.0
    finally:
        release.set()
        await runner.close()


async def test_cancelled_background_read_must_not_resurrect_paused_task(tmp_path, links, monkeypatch):
    root = tmp_path / "work"
    path = await mapped(root, links, "a.txt")
    path.write_bytes(b"edit")
    os.utime(path, (100, 100))
    monkeypatch.setattr(sync_runner, "STARTUP_HASH_BYTES", 1, raising=False)
    runner = SyncTaskRunner(link_service=links)
    t = task(root, sync_mode="upload_only")
    await runner._scan_for_unlinked_files(t)
    job = runner._startup_audits[t.id]
    runner.cancel_task(t.id)
    await asyncio.gather(job, return_exceptions=True)
    assert t.id not in runner._pending_uploads
    assert t.id not in runner._initial_upload_scanned
    assert not runner._startup_audits
    await runner.close()


async def test_queue_read_error_never_consumes_the_edit(tmp_path, links):
    root = tmp_path / "work"
    path = await mapped(root, links, "a.txt")
    path.write_bytes(b"edit")
    runner = SyncTaskRunner(link_service=links)
    t = task(root, sync_mode="upload_only")
    runner._initial_upload_scanned.add(t.id)
    runner.queue_local_change(t.id, path, changed_at=42)
    links.pending_reviews = AsyncMock(side_effect=OSError("database busy"))
    with pytest.raises(OSError, match="database busy"):
        await runner.run_scheduled_upload(t)
    assert runner._pending_uploads[t.id][str(path)] == 42
