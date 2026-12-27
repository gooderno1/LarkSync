"""Isolated two-identity conversion and switch. No Feishu credentials or network."""

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest
from test_legacy_file_bindings import isolated_links, task  # noqa: F401

from src.services.collaboration import Collaboration
from src.services.drive_service import DriveFile, DriveFileList
from src.services.file_workspace import FileWorkspace, WorkspaceError
from src.services.import_task_service import ImportTaskError
from src.services.markdown_identity import direction_allowed
from src.services.sync_path_mode import PathSyncRule
from src.services.transfer_guard import fingerprint, history_dir

pytestmark = pytest.mark.asyncio


class Scenario:
    def __init__(self, root, links):
        self.ws = FileWorkspace(task(root, sync_mode="bidirectional"), links)
        self.main = root / "报告.md"
        self.copy = root / "报告（副本）.md"
        self.source = b"\xef\xbb\xbf# Title\r\n\r\nexact\r\n"
        self.projected = "# Title\n\nexact\n"
        self.revision = 10
        self.cloud = [DriveFile(token="raw", type="file", name=self.main.name, parent_token="root")]
        self.docs = SimpleNamespace(
            read_revision=AsyncMock(side_effect=lambda token: self.revision),
            list_blocks=AsyncMock(return_value=[]),
        )
        self.transcoder = SimpleNamespace(to_markdown=AsyncMock(side_effect=lambda *a, **k: self.projected))
        self.drive = SimpleNamespace(
            list_files=AsyncMock(side_effect=lambda *a, **k: DriveFileList(files=self.cloud))
        )
        self.files = SimpleNamespace(matches_file=AsyncMock(return_value=True))

        async def submit(**kwargs):
            self.cloud.append(
                DriveFile(
                    token="online",
                    type="docx",
                    name=kwargs["file_name"],
                    parent_token="root",
                    modified_time="1700000000",
                )
            )
            return SimpleNamespace(ticket="job")

        self.imports = SimpleNamespace(
            create_import_task=AsyncMock(side_effect=submit),
            wait_for_result=AsyncMock(return_value="online"),
        )
        self.svc = Collaboration(self.ws, self.drive, self.docs, self.transcoder, self.files, self.imports)

    async def seed(self):
        self.main.parent.mkdir()
        self.main.write_bytes(self.source)
        await self.ws.links.upsert_link(
            str(self.main),
            "raw",
            "file",
            "task",
            cloud_parent_token="root",
            local_hash=fingerprint(self.main),
            local_size=len(self.source),
            cloud_name=self.main.name,
        )
        return self

    async def bound(self, path=None):
        row = self.ws.row(await self.ws.links.get_by_local_path(str(path or self.main)))
        return await self.ws.resolve(row.path, row.binding)

    async def preview(self):
        return await self.svc.inspect(await self.bound())

    async def action(self, action, proof=None):
        proof = proof or (await self.preview()).proof
        return await self.svc.inspect(await self.bound(), action=action, proof=proof)


async def test_copy_keeps_original_and_switch_is_explicit_and_reversible(tmp_path, links):
    s = await Scenario(tmp_path / "work", links).seed()
    preview = await s.preview()
    assert preview.state == "new" and preview.partner == s.copy.name
    assert not s.copy.exists()
    s.imports.create_import_task.assert_not_awaited()
    original = await s.bound()
    copy = await s.action("create", preview.proof)
    assert copy.state == "independent" and copy.can_switch
    assert s.main.read_bytes() == s.copy.read_bytes() == s.source
    assert (await s.bound()).link.cloud_token == "raw"
    assert (await s.bound(s.copy)).link.cloud_token == "online"
    s.imports.create_import_task.assert_awaited_once_with(
        file_token="raw", mount_key="root", file_extension="md", file_name=s.copy.stem, before_retry=ANY
    )
    assert (history_dir("task", s.main) / fingerprint(s.main)).read_bytes() == s.source
    with pytest.raises(WorkspaceError):
        await s.svc.inspect(original, action="create", proof=preview.proof)
    active = await s.action("switch", copy.proof)
    assert active.state == "online" and s.main.read_bytes() == s.source
    assert (await s.bound()).link.cloud_token == "online"
    held = (await s.bound(s.copy)).link
    assert held.cloud_token == "raw" and held.pair_role == "retained"
    for direction in ("upload", "download"):
        assert not direction_allowed(s.ws.task, held, direction)
    assert (await s.action("undo", active.proof)).state == "independent"
    assert (await s.bound()).link.cloud_token == "raw" and (
        await s.bound(s.copy)
    ).link.cloud_token == "online"
    assert s.main.read_bytes() == s.copy.read_bytes() == s.source
    assert s.imports.create_import_task.await_count == 1


@pytest.mark.parametrize(
    "issue",
    [
        "local_changed",
        "remote_changed",
        "wrong_identity",
        "warning",
        "partial",
        "revision",
        "no_receipt",
        "local_collision",
        "cloud_collision",
        "folder_rule",
        "ignored",
        "stale_proof",
    ],
)
async def test_unconfirmed_creation_never_switches_or_overwrites_original(tmp_path, links, issue):
    s = await Scenario(tmp_path / "work", links).seed()
    first = await s.preview()
    if issue == "local_changed":
        s.main.write_bytes(b"unsubmitted")
    elif issue == "remote_changed":
        s.files.matches_file.return_value = False
    elif issue == "wrong_identity":
        s.imports.wait_for_result.return_value = "raw"
    elif issue == "warning":
        s.imports.wait_for_result.side_effect = ImportTaskError("truncated")
    elif issue == "partial":
        s.projected = "# Title"
    elif issue == "revision":
        s.docs.read_revision.side_effect = [3, 4]
    elif issue == "no_receipt":
        s.imports.create_import_task.side_effect = TimeoutError()
    elif issue == "local_collision":
        s.copy.write_text("other")
    elif issue == "cloud_collision":
        s.cloud.append(DriveFile(token="other", type="docx", name=s.copy.stem))
    elif issue == "folder_rule":
        s.ws.task.path_sync_rules = [PathSyncRule(path=s.copy.name, kind="file", sync_mode="download_only")]
    elif issue == "ignored":
        s.ws.task.ignored_subpaths = [s.copy.name]
    elif issue == "stale_proof":
        first.proof = "0" * 64
    if issue == "partial":
        result = await s.action("create", first.proof)
        assert not result.can_switch and result.warnings and result.diff
        with pytest.raises(WorkspaceError):
            await s.action("switch", result.proof)
    else:
        with pytest.raises((WorkspaceError, TimeoutError, ImportTaskError)):
            await s.action("create", first.proof)
    if issue in ("warning", "no_receipt"):
        with pytest.raises((WorkspaceError, TimeoutError, ImportTaskError)):
            await s.action("create", first.proof)
        assert s.imports.create_import_task.await_count == 1
    if issue in (
        "local_collision",
        "cloud_collision",
        "folder_rule",
        "ignored",
        "stale_proof",
        "local_changed",
        "remote_changed",
    ):
        s.imports.create_import_task.assert_not_awaited()
    if issue == "local_collision":
        assert s.copy.read_text() == "other"
    assert s.main.read_bytes() == (b"unsubmitted" if issue == "local_changed" else s.source)
    assert (await s.bound()).link.cloud_token == "raw"


@pytest.mark.parametrize(
    "issue",
    ["raw_local", "online_local", "revision", "raw_remote", "proof", "missing_online", "download_only"],
)
async def test_switch_requires_fresh_unchanged_content_and_membership(tmp_path, links, issue):
    s = await Scenario(tmp_path / "work", links).seed()
    initial = await s.action("create")
    if issue == "raw_local":
        s.main.write_bytes(b"change")
    if issue == "online_local":
        s.copy.write_bytes(b"change")
    if issue == "revision":
        s.revision += 1
    if issue == "raw_remote":
        s.files.matches_file.return_value = False
    if issue == "proof":
        initial.proof = "0" * 64
    if issue == "missing_online":
        s.cloud.pop()
    if issue == "download_only":
        s.ws.task.sync_mode = "download_only"
    with pytest.raises(WorkspaceError):
        await s.action("switch", initial.proof)
    assert (await s.bound()).link.cloud_token == "raw"
    assert (await s.bound(s.copy)).link.cloud_token == "online"


async def test_undo_after_verified_edits_preserves_both_latest_files(tmp_path, links):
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
    await s.action("undo")
    assert s.main.read_bytes() == s.source and s.copy.read_bytes() == b"new cloud"
    assert (await s.bound(s.copy)).link.local_hash == fingerprint(s.copy)
    assert (await s.bound()).link.local_hash == fingerprint(s.main)
    assert (history_dir("task", s.main) / fingerprint(s.copy)).read_bytes() == b"new cloud"


@pytest.mark.parametrize("content", ["![image](assets/x.png)", "[pdf](item.pdf#page=4)", "![[file.jpg]]"])
async def test_import_cannot_silently_attest_local_resources(tmp_path, links, content):
    s = Scenario(tmp_path / "work", links)
    s.source = content.encode()
    s.projected = content
    await s.seed()
    assert (await s.preview()).warnings
    report = await s.action("create")
    assert not report.can_switch and report.warnings
    with pytest.raises(WorkspaceError):
        await s.action("switch", report.proof)


async def test_endpoint_uses_task_identity_and_exclusive_gate(tmp_path, links, monkeypatch):
    import httpx
    from fastapi import FastAPI

    from src.api import file_workspace as api
    from src.api import sync_tasks as sync

    s = await Scenario(tmp_path / "work", links).seed()
    app = FastAPI()
    app.include_router(api.router)
    monkeypatch.setattr(sync.service, "get_task", AsyncMock(return_value=s.ws.task))
    monkeypatch.setattr(sync.service, "local_roots_for_protection", AsyncMock(return_value=(s.ws.root,)))
    monkeypatch.setattr(sync.runner, "_link_service", links)
    monkeypatch.setattr(
        sync.runner,
        "_resolve_download_runtime_services",
        lambda: SimpleNamespace(
            drive_service=s.drive,
            docx_service=s.docs,
            transcoder=s.transcoder,
            file_downloader=s.files,
            owned_services=[],
        ),
    )
    monkeypatch.setattr(sync, "_enforce_task_runtime", lambda **kwargs: None)
    s.imports.close = AsyncMock()
    monkeypatch.setattr(api, "ImportTaskService", lambda: s.imports)
    url = "/sync/tasks/task/files/collaboration"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://local.test"
    ) as http:
        body = {"path": s.main.name, "binding": (await s.bound()).binding}
        assert (await http.post(url, json={**body, "file_token": "other"})).status_code == 422
        first = (await http.post(url, json=body)).json()
        create = {**body, "action": "create", "proof": first["proof"]}
        with sync.runner.file_operation("task"):
            assert (await http.post(url, json=create)).status_code == 409
        result = await http.post(url, json=create)
        assert result.status_code == 200 and result.json()["can_switch"]
        assert "cloud_token" not in result.text and "ticket" not in result.text
        assert (await http.post(url, json=create)).status_code == 409
        assert s.imports.create_import_task.await_count == 1


@pytest.mark.parametrize("operation", ["create", "undo"])
async def test_restart_after_interrupt_does_not_recreate_or_mix_either_file(
    tmp_path, links, monkeypatch, operation
):
    from src.services import collaboration as module

    s = await Scenario(tmp_path / "work", links).seed()
    if operation == "undo":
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
    installer = module.install_projection

    def stop(*args):
        installer(*args)
        raise OSError("interrupted before commit")

    with monkeypatch.context() as m:
        m.setattr(module, "install_projection", stop)
        with pytest.raises(OSError):
            await s.action(operation)
    for path in (s.main, s.copy):
        link = (await s.bound(path)).link
        assert link.protected_binding
        assert all(not direction_allowed(s.ws.task, link, d) for d in ("upload", "download"))
    s.svc = Collaboration(s.ws, s.drive, s.docs, s.transcoder, s.files, s.imports)
    report = await s.action("resume")
    assert report.state == "independent"
    assert s.imports.create_import_task.await_count == 1
    assert s.main.read_bytes() == s.source
    assert s.copy.read_bytes() == (s.source if operation == "create" else b"new cloud")


async def test_restarted_scheduler_and_forced_transfer_preserve_frozen_peer(tmp_path, links):
    from test_legacy_file_bindings import node
    from test_legacy_review_regressions import complete_drive

    from src.services.sync_runner import SyncTaskRunner, SyncTaskStatus

    s = await Scenario(tmp_path / "work", links).seed()
    await s.action("create")
    await s.action("switch")
    s.ws.task.md_sync_mode = "enhanced"
    files = [node("raw", s.main.name, "file", 1700000200), node("online", s.copy.stem, "docx")]
    drive = complete_drive(files)
    s.docs.replace_document_content = AsyncMock(side_effect=AssertionError("should not update"))
    uploader = SimpleNamespace(publish_snapshot=AsyncMock(side_effect=AssertionError("should not update")))
    s.files.download = AsyncMock(side_effect=AssertionError("should not download"))
    runner = SyncTaskRunner(
        link_service=links,
        drive_service=drive,
        docx_service=s.docs,
        file_uploader=uploader,
        file_downloader=s.files,
        transcoder=s.transcoder,
    )
    runner._sync_markdown_mirror_copy = AsyncMock(side_effect=AssertionError("no mirror"))
    await runner.run_task(s.ws.task)
    status = runner.get_status(s.ws.task.id)
    assert status.state == "success" and status.failed_files == 0
    s.copy.write_bytes(b"unrelated")
    with pytest.raises(RuntimeError):
        await runner._upload_path(
            s.ws.task,
            SyncTaskStatus("task", trigger_source="conflict_resolution"),
            s.copy,
            s.docs,
            uploader,
            drive,
            None,
            force=True,
        )
    runner._sync_markdown_mirror_copy.assert_not_awaited()
    s.files.download.assert_not_awaited()
    uploader.publish_snapshot.assert_not_awaited()
    s.docs.replace_document_content.assert_not_awaited()
    assert s.main.read_bytes() == s.source and s.copy.read_bytes() == b"unrelated"
    assert (await s.bound(s.copy)).link.pair_role == "retained"


async def test_explicit_throttle_does_not_replay_after_raw_replacement(tmp_path, links):
    from src.services.import_task_service import ImportTaskService

    s = await Scenario(tmp_path / "work", links).seed()

    async def request(method, url, **kwargs):
        assert method == "POST"
        s.files.matches_file.return_value = False
        await kwargs["before_retry"]()
        pytest.fail("never replay after remote change")

    client = SimpleNamespace(request_with_retry=AsyncMock(side_effect=request))
    s.svc.imports = ImportTaskService(client=client)
    with pytest.raises(WorkspaceError):
        await s.action("create")
    assert client.request_with_retry.await_count == 1
    assert s.main.read_bytes() == s.source and not s.copy.exists()
