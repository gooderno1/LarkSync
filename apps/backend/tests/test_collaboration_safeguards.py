from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_collaboration import Scenario
from test_legacy_file_bindings import isolated_links  # noqa: F401

from src.services.collaboration import Collaboration
from src.services.file_workspace import WorkspaceError
from src.services.sync_delete_sync_service import SyncDeleteSyncService
from src.services.sync_path_mode import PathSyncRule
from src.services.sync_runner import SyncTaskStatus
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import fingerprint

pytestmark = pytest.mark.asyncio


def resource(s):
    retrieved = []

    async def download(*, file_token, file_name, target_dir, mtime):
        retrieved.append(file_token)
        (target_dir / file_name).write_bytes(b"new cloud asset")

    s.docs.list_blocks.return_value = [
        {"block_id": "root", "block_type": 1, "children": ["f"]},
        {"block_id": "f", "block_type": 23, "parent_id": "root", "file": {"token": "r", "name": "a.pdf"}},
    ]
    s.svc.transcoder = DocxTranscoder(
        downloader=SimpleNamespace(), file_downloader=SimpleNamespace(download=download)
    )
    return retrieved


@pytest.mark.parametrize("rule", ["ignored", "upload_only"])
async def test_restricted(tmp_path, links, rule):
    s = await Scenario(tmp_path / "work", links).seed()
    if rule == "ignored":
        s.ws.task.ignored_subpaths = ["attachments"]
    else:
        s.ws.task.path_sync_rules = [PathSyncRule(path="attachments", kind="folder", sync_mode="upload_only")]
    got = resource(s)
    with pytest.raises(RuntimeError):
        await s.action("create")
    assert len(got) == 0


async def test_collision(tmp_path, links):
    s = await Scenario(tmp_path / "work", links).seed()
    dest = s.main.parent / "attachments" / "a.pdf"
    dest.parent.mkdir()
    dest.write_bytes(b"local change")
    resource(s)
    with pytest.raises(WorkspaceError):
        await s.action("create")
    assert dest.read_bytes() == b"local change"
    main = (await s.bound()).link
    assert main.pair_role is None


async def test_delete_copy(tmp_path, links):
    s = await Scenario(tmp_path / "work", links).seed()
    await s.action("create")
    s.copy.unlink()
    s.ws.task.delete_policy = "strict"
    ts = SimpleNamespace(
        list_pending=AsyncMock(
            return_value=[
                SimpleNamespace(
                    id="x", source="local", cloud_type="docx", cloud_token="online", local_path=str(s.copy)
                )
            ]
        ),
        mark_status=AsyncMock(),
    )
    s.drive.delete_file = AsyncMock()
    service = SyncDeleteSyncService(
        link_service=links,
        tombstone_service=ts,
        block_service=SimpleNamespace(replace_blocks=AsyncMock()),
        should_ignore_path=lambda *x: False,
        local_trash_dir_name="trash",
    )
    await service.process_pending_deletes(
        task=s.ws.task,
        status=SyncTaskStatus("task"),
        drive_service=s.drive,
        record_event=lambda *a: None,
        silence_path=lambda *a: None,
    )
    s.drive.delete_file.assert_not_awaited()
    await s.preview()


async def test_remote_change_during_switch(tmp_path, links):
    s = await Scenario(tmp_path / "work", links).seed()
    creation = await s.action("create")

    def edit_during_projection(*args, **kwargs):
        s.files.matches_file.return_value = False
        return s.projected

    s.transcoder.to_markdown.side_effect = edit_during_projection
    with pytest.raises(WorkspaceError):
        await s.action("switch", creation.proof)
    assert (await s.bound()).link.pair_role == "source"


async def test_resume_undo_must_verify(tmp_path, links, monkeypatch):
    from src.services import collaboration as module

    s = await Scenario(tmp_path / "work", links).seed()
    await s.action("create")
    await s.action("switch")
    s.main.write_bytes(b"new cloud")
    s.projected = "new cloud"
    s.revision = 12
    await links.upsert_link(
        str(s.main),
        "online",
        "docx",
        "task",
        local_hash=fingerprint(s.main),
        local_size=9,
        cloud_revision="doc|r=12",
    )
    real_install = module.install_projection

    def stop(*a):
        real_install(*a)
        raise OSError("interrupted before commit")

    with monkeypatch.context() as m:
        m.setattr(module, "install_projection", stop)
        with pytest.raises(OSError):
            await s.action("undo")
    assert (await s.bound()).link.protected_binding
    assert s.main.read_bytes() == b"new cloud"
    s.files.matches_file.return_value = False
    s.revision += 1
    s.svc = Collaboration(s.ws, s.drive, s.docs, s.transcoder, s.files, s.imports)
    with pytest.raises(WorkspaceError):
        await s.action("resume")
    assert (await s.bound()).link.protected_binding
    assert s.main.read_bytes() == b"new cloud"


async def test_autolink(tmp_path, links):
    s = Scenario(tmp_path / "work", links)
    s.projected = "<https://example.invalid/a.pdf#page=5>"
    s.source = s.projected.encode()
    await s.seed()
    result = await s.action("create")
    assert not result.can_switch


async def test_exit_interrupted_creation_keeps_original_enabled_and_review_gate(tmp_path, links, monkeypatch):
    from src.services import collaboration as module

    s = await Scenario(tmp_path / "work", links).seed()
    with monkeypatch.context() as m:
        m.setattr(module, "install_projection", lambda *args: (_ for _ in ()).throw(OSError("no space")))
        with pytest.raises(OSError):
            await s.action("create")
    s.revision += 1
    with pytest.raises(WorkspaceError):
        await s.action("resume")
    preview = await s.preview()
    assert preview.can_detach
    await s.action("detach", preview.proof)
    assert (await s.bound()).link.pair_role is None
    assert (await s.bound(s.copy)).link.review_pending
    assert s.main.read_bytes() == s.source and not s.copy.exists()
    assert s.imports.create_import_task.await_count == 1


async def test_detach_is_explicit_when_both_files_exist(tmp_path, links):
    s = await Scenario(tmp_path / "work", links).seed()
    report = await s.action("create")
    assert report.can_detach
    with pytest.raises(WorkspaceError):
        await s.action("detach", "a" * 64)
    await s.action("detach", report.proof)
    assert all(link.pair_role is None for link in await links.list_by_task("task"))
    assert s.main.read_bytes() == s.copy.read_bytes()
    assert (await s.bound(s.copy)).link.cloud_token == "online"


async def test_changed_or_missing_copy_preserves_recovery_action(tmp_path, links):
    s = await Scenario(tmp_path / "work", links).seed()
    await s.action("create")
    s.copy.unlink()
    report = await s.preview()
    assert not report.can_switch and report.can_detach
    await s.action("detach", report.proof)
    assert (await s.bound(s.copy)).link.review_pending
    assert (await s.bound()).link.pair_role is None


async def test_allowed_resource(tmp_path, links):
    s = await Scenario(tmp_path / "work", links).seed()
    calls = resource(s)
    report = await s.action("create")
    assert len(calls) == 1
    assert (s.main.parent / "attachments" / "a.pdf").read_bytes() == b"new cloud asset"
    assert report.state == "independent" and not report.can_switch


async def test_reset_then_upload(tmp_path, links, monkeypatch):
    from fastapi import HTTPException

    from src.api import sync_tasks as sync

    s = await Scenario(tmp_path / "work", links).seed()
    await s.action("create")
    await s.action("switch")
    monkeypatch.setattr(sync.service, "get_task", AsyncMock(return_value=s.ws.task))
    monkeypatch.setattr(sync, "SyncLinkService", lambda: links)
    monkeypatch.setattr(sync, "SyncTombstoneService", lambda: SimpleNamespace(delete_by_task=AsyncMock()))
    with pytest.raises(HTTPException) as exc:
        await sync.reset_task_links("task")
    assert exc.value.status_code == 409
    assert (await s.bound(s.copy)).link.pair_role == "retained"


async def test_watcher_and_create(tmp_path, links):
    import time

    from src.core.file_watch import FileChangeEvent
    from src.services.sync_runner import SyncTaskRunner

    s = await Scenario(tmp_path / "work", links).seed()
    s.ws.task.delete_policy = "strict"
    s.drive.delete_file = AsyncMock()
    runner = SyncTaskRunner(link_service=links, drive_service=s.drive, docx_service=s.docs)

    async def edit_during_job(*args):
        s.main.unlink()
        await runner._handle_local_event(
            s.ws.task, FileChangeEvent("deleted", str(s.main), None, time.time())
        )
        s.main.write_bytes(s.source)
        return "online"

    s.imports.wait_for_result.side_effect = edit_during_job
    with runner.file_operation("task"):
        await s.action("create")
    s.drive.delete_file.assert_not_awaited()


async def test_missing_retained_original_can_be_recovered_without_overwrite(tmp_path, links):
    s = await Scenario(tmp_path / "work", links).seed()
    await s.action("create")
    await s.action("switch")
    s.copy.unlink()
    report = await s.preview()
    assert report.can_recover and not report.can_undo
    s.copy.write_bytes(b"unrelated")
    with pytest.raises(WorkspaceError):
        await s.action("recover", report.proof)
    assert s.copy.read_bytes() == b"unrelated"
    s.copy.unlink()
    assert (await s.action("recover")).can_undo
    assert s.copy.read_bytes() == s.source
    assert (await s.bound(s.copy)).link.pair_role == "retained"
