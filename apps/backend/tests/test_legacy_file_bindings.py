"""The upgrade may classify identities, but must never guess an old document's trusted revision."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import pytest_asyncio
from test_sync_runner import (
    FakeDocxService,
    FakeDriveService,
    FakeFileDownloader,
    FakeTranscoder,
)

from src.db.session import CURRENT_SCHEMA_VERSION, dispose_engines, get_session_maker, init_db
from src.services.drive_service import DriveFile, DriveFileList, DriveNode
from src.services.sync_link_service import SyncLinkService
from src.services.sync_path_mode import PathSyncRule
from src.services.sync_runner import SyncTaskRunner
from src.services.sync_task_service import SyncTaskItem
from src.services.transfer_guard import fingerprint

pytestmark = pytest.mark.asyncio


def task(root, **kwargs):
    return SyncTaskItem(
        "task",
        None,
        str(root),
        "root",
        None,
        None,
        kwargs.pop("sync_mode", "download_only"),
        "full",
        True,
        10,
        20,
        **kwargs,
    )


def node(token, name, kind, modified=1700000000):
    return DriveNode(token=token, name=name, type=kind, modified_time=str(modified), parent_token="root")


class Docs(FakeDocxService):
    async def read_revision(self, token):
        return 11


class PaginatedDrive(FakeDriveService):
    def __init__(self, files):
        super().__init__(DriveNode(token="root", name="root", type="folder"))
        self.files = files

    async def list_files(self, folder_token, **kwargs):
        return DriveFileList(files=[DriveFile.model_validate(f.model_dump()) for f in self.files])

    async def scan_folder(self, folder_token, name=None, *, skip_folder=None, on_file=None):
        if on_file:
            for item in self.files:
                on_file(item, ())
        return self._tree


async def run(links, task, files, docs=None, transcoder=None):
    runner = SyncTaskRunner(
        link_service=links,
        drive_service=PaginatedDrive(files),
        docx_service=docs or Docs(),
        transcoder=transcoder or FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
    )
    await runner.run_task(task)
    return runner.get_status(task.id)


@pytest_asyncio.fixture(name="links")
async def isolated_links(tmp_path, monkeypatch):
    monkeypatch.setattr("src.services.transfer_guard.data_dir", lambda: tmp_path / "private")
    url = f"sqlite+aiosqlite:///{(tmp_path / 'isolated.db').as_posix()}"
    from src.core.config import ConfigManager

    monkeypatch.setattr(ConfigManager.get().config, "database_url", url)
    await init_db(url)
    try:
        yield SyncLinkService(get_session_maker(url))
    finally:
        await dispose_engines()


async def test_v14_migration_protects_old_docx_and_preserves_identity_once(tmp_path):
    db = tmp_path / "pre.db"
    url = f"sqlite+aiosqlite:///{db.as_posix()}"
    await init_db(url)
    links = SyncLinkService(get_session_maker(url))
    for kind, name in [("docx", "old.md"), ("file", "native.md"), ("file", "report.pdf")]:
        await links.upsert_link(
            str(tmp_path / name), name, kind, "t", cloud_revision="old", local_hash="known"
        )
    await dispose_engines()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE sync_meta SET value='14' WHERE key='schema_version'")
        # Recreate the historical schema, before either v17 index existed.
        conn.execute("DROP INDEX IF EXISTS idx_review_queue")
        conn.execute("DROP INDEX IF EXISTS idx_sync_object_bindings")
        for field in [
            "cloud_name", "review_pending", "via_shortcut", "review_checked_at", "review_result",
            "review_seen_mtime",
        ]:
            conn.execute("ALTER TABLE sync_links DROP COLUMN " + field)
    await init_db(url)
    await init_db(url)
    backups = list(tmp_path.glob(f"pre.db.pre-v{CURRENT_SCHEMA_VERSION}-*.bak"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert backup.execute("SELECT value FROM sync_meta WHERE key='schema_version'").fetchone() == ("14",)
        assert backup.execute("SELECT count(*) FROM sync_links").fetchone() == (3,)
    links = SyncLinkService(get_session_maker(url))
    rows = {row.cloud_token: row for row in await links.list_by_task("t")}
    assert set(rows) == {"old.md", "native.md", "report.pdf"}
    assert rows["old.md"].review_pending and rows["old.md"].cloud_revision == "old"
    assert not rows["native.md"].review_pending and not rows["report.pdf"].review_pending
    assert all(item.local_hash == "known" for item in rows.values())
    await dispose_engines()


@pytest.mark.parametrize("existing", ["file", "docx", None])
async def test_mixed_md_docx_across_pages_preserve_old_path_and_other_object(tmp_path, links, existing):
    root = tmp_path / "work"
    root.mkdir()
    original = root / "same.md"
    if existing:
        token = "binary" if existing == "file" else "document"
        original.write_bytes(b"data" if existing == "file" else b"# document")
        await links.upsert_link(
            str(original),
            token,
            existing,
            "task",
            local_hash=fingerprint(original),
            cloud_mtime=1,
            cloud_revision="base|r=11",
        )
    files = [
        node("document", "same", "docx", 1800000000),
        *[node(str(i), f"ignore/{i}.tmp", "file") for i in range(256)],
        node("binary", "same.md", "file"),
    ]
    sync_task = task(root)
    await run(links, sync_task, files)
    mapping = {
        r.cloud_token: Path(r.local_path)
        for r in await links.list_by_task("task")
        if r.cloud_token in {"binary", "document"}
    }
    assert len(mapping) == 2 and len(set(mapping.values())) == 2
    assert mapping["document" if existing == "docx" else "binary"] == original
    assert mapping["binary"].read_bytes() == b"data"
    assert mapping["document"].read_text() == "# document"
    assert (await links.get_by_local_path(str(mapping["binary"]))).cloud_name == "same.md"
    await run(links, sync_task, list(reversed(files)))
    assert {
        r.cloud_token: Path(r.local_path)
        for r in await links.list_by_task("task")
        if r.cloud_token in mapping
    } == mapping


async def test_collision_never_takes_existing_local_or_a_separately_named_cloud_path(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    local = root / "same（在线文档）.md"
    local.write_bytes(b"offline")
    files = [
        node("online", "same", "docx"),
        node("raw", "same.md", "file"),
        node("other", "same（在线文档）.md", "file"),
    ]
    await run(links, task(root), files)
    assert local.read_bytes() == b"offline"
    mapping = {r.cloud_token: Path(r.local_path) for r in await links.list_by_task("task")}
    assert mapping["online"].read_text() == "# online"
    assert mapping["online"] != local and mapping["raw"] == root / "same.md"


async def test_alias_cannot_escape_direction_on_natural_path(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    rule = PathSyncRule(path="same.md", kind="file", sync_mode="upload_only")
    await run(
        links,
        task(root, path_sync_rules=[rule]),
        [node("document", "same", "docx"), node("binary", "same.md", "file")],
    )
    assert not list(root.glob("*.md"))


@pytest.mark.parametrize("matches", [True, False])
async def test_legacy_baseline_is_evidence_not_permission_to_overwrite(tmp_path, links, matches):
    root = tmp_path / "work"
    root.mkdir()
    original = root / "legacy.md"
    before = b"# old" if matches else b"# original [page](file.pdf#page=17)"
    original.write_bytes(before)
    stamp = original.stat().st_mtime_ns
    await links.upsert_link(
        str(original),
        "old",
        "docx",
        "task",
        local_hash=fingerprint(original),
        cloud_mtime=9999999999,
        cloud_revision="legacy",
        review_pending=True,
    )
    await run(links, task(root), [node("old", "legacy", "docx")])
    link = await links.get_by_local_path(str(original))
    assert link.cloud_token == "old" and link.cloud_type == "docx" and link.review_pending != matches
    assert (link.cloud_revision.endswith("|r=11")) == matches
    assert original.read_bytes() == before and original.stat().st_mtime_ns == stamp
    if not matches:
        await run(links, task(root), [node("old", "legacy", "docx", 10000000000)])
        assert original.read_bytes() == before
        from src.services.transfer_guard import history_dir

        assert (history_dir("task", original) / fingerprint(original)).read_bytes() == before


@pytest.mark.parametrize("action", ["local", "cloud", "copy", "stale", "direction"])
async def test_historical_resolution_previews_revalidates_and_archives_both(tmp_path, links, action):
    from src.services.file_workspace import FileWorkspace, WorkspaceError
    from src.services.legacy_documents import LegacyDocuments
    from src.services.transfer_guard import history_dir

    root = tmp_path / "work"
    root.mkdir()
    path = root / "legacy.md"
    path.write_text("offline", encoding="utf8")
    old = fingerprint(path)
    await links.upsert_link(str(path), "old", "docx", "task", local_hash=old, review_pending=True)
    ws = FileWorkspace(task(root, sync_mode="bidirectional"), links)
    row = (await ws.search("", 0, 30))["items"][0]
    assert row.review_pending
    pending = await ws.resolve(row.path, row.binding)
    svc = LegacyDocuments(ws, Docs(), FakeTranscoder())
    diff = await svc.inspect(pending, {"old": path})
    assert diff.current_hash == old and diff.selected_hash != old and diff.can_upload and diff.can_download
    assert path.read_text() == "offline"
    if action in {"stale", "direction"}:
        if action == "stale":
            path.write_text("edit")
        else:
            ws.task.sync_mode = "upload_only"
        with pytest.raises(WorkspaceError):
            await svc.inspect(
                pending,
                {"old": path},
                action="cloud",
                proof=diff.proof,
                mtime=1700000000,
                cloud_name="legacy",
            )
        assert (await links.get_by_local_path(str(path))).review_pending
        return
    outcome = await svc.inspect(
        pending, {"old": path}, action=action, proof=diff.proof, mtime=1700000000, cloud_name="legacy"
    )
    link = await links.get_by_local_path(str(path))
    assert link.cloud_token == "old" and link.review_pending == (action == "copy")
    assert path.read_text() == ("# old" if action == "cloud" else "offline")
    assert Path(outcome.saved_path).read_text() == "# old"
    if action != "copy":
        assert link.cloud_revision.endswith("|r=11") and link.local_hash == diff.selected_hash
        assert (history_dir("task", path) / old).read_text() == "offline"


async def test_local_alias_upload_keeps_original_cloud_filename(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from test_file_uploader import FakeClient

    from src.services.file_downloader import FileDownloader
    from src.services.file_uploader import FileUploader

    path = tmp_path / "same（原文件）.md"
    path.write_bytes(b"updated")
    client = FakeClient([{"code": 0, "data": {"file_token": "raw", "version": "42"}}])
    monkeypatch.setattr(FileDownloader, "matches_file", AsyncMock(return_value=True))
    await FileUploader(client=client).publish_snapshot(
        path, "root", existing_token="raw", expected_hash="before", expected_size=3, remote_name="same.md"
    )
    assert client.requests[0][2]["data"]["file_name"] == "same.md"
    assert client.requests[0][2]["files"]["file"][0] == "same.md"


async def test_same_cloud_revision_never_writes_lossy_projection_over_source(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "design.md"
    path.write_bytes(b"# original [page](file.pdf#page=17)")
    digest = fingerprint(path)
    await links.upsert_link(
        str(path),
        "bound",
        "docx",
        "task",
        local_hash=digest,
        cloud_mtime=1,
        cloud_revision="bound|r=11",
        cloud_name="design",
    )
    await run(links, task(root), [node("bound", "design", "docx")])
    assert fingerprint(path) == digest
    link = await links.get_by_local_path(str(path))
    assert link.cloud_mtime == 1700000000 and link.cloud_revision.endswith("|r=11")


async def test_remote_revision_not_hidden_by_local_clock_skew(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "design.md"
    path.write_bytes(b"# previous")
    await links.upsert_link(
        str(path),
        "bound",
        "docx",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1900000000,
        cloud_revision="bound|r=10",
    )
    await run(links, task(root), [node("bound", "design", "docx")])
    assert path.read_text() == "# bound"
    assert (await links.get_by_local_path(str(path))).cloud_revision.endswith("|r=11")


async def test_legacy_api_mock_does_not_require_real_drive(tmp_path, links, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import FastAPI

    from src.api import file_workspace as api
    from src.api import sync_tasks as sync
    from src.services.drive_service import DriveFile, DriveFileList

    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    path.write_text("local")
    await links.upsert_link(str(path), "id1", "docx", "task", review_pending=True)
    await links.upsert_link(str(root / "extra.md"), "id2", "file", "task")
    ws_task = task(root)
    monkeypatch.setattr(sync.service, "get_task", AsyncMock(return_value=ws_task))
    monkeypatch.setattr(sync.service, "local_roots_for_protection", AsyncMock(return_value=(root,)))
    monkeypatch.setattr(sync.runner, "_link_service", links)
    drive = SimpleNamespace(
        list_files=AsyncMock(
            return_value=DriveFileList(
                files=[DriveFile(token="id1", type="docx", name="A", modified_time="1700000000")]
            )
        )
    )
    monkeypatch.setattr(
        sync.runner,
        "_resolve_download_runtime_services",
        lambda: SimpleNamespace(
            drive_service=drive, docx_service=Docs(), transcoder=FakeTranscoder(), owned_services=[]
        ),
    )
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test.local"
    ) as http:
        url = "/sync/tasks/task/files"
        items = (await http.get(url + "?pending=true")).json()["items"]
        assert len(items) == 1 and items[0]["review_pending"]
        selection = {k: items[0][k] for k in ("path", "binding")}
        report = await http.post(url + "/review", json=selection)
        assert report.status_code == 200 and report.json()["can_download"] and not report.json()["can_upload"]
        decision = {**selection, "proof": report.json()["proof"], "action": "cloud"}
        result = await http.post(url + "/review", json=decision)
        assert result.status_code == 200 and result.json()["verified"] and path.read_text() == "# id1"
        assert (await http.post(url + "/review", json=decision)).status_code == 409


async def test_moved_object_never_binds_a_second_local_path(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "a.md"
    path.write_bytes(b"first")
    await links.upsert_link(
        str(path), "same", "file", "task", local_hash=fingerprint(path), cloud_name="a.md"
    )
    status = await run(links, task(root), [node("same", "renamed.md", "file")])
    assert path.read_bytes() == b"first" and not (root / "renamed.md").exists()
    assert len(await links.list_by_task("task")) == 1
    assert status.failed_files == 0 and status.state == "needs_review"
    assert status.review_files == status.protected_files == 1


@pytest.mark.parametrize("kind", ["renamed", "shortcut", "missing"])
async def test_never_upload_through_unverified_alias(tmp_path, links, kind):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.services.drive_service import DriveFile, DriveFileList
    from src.services.sync_runner_state import SyncTaskStatus

    root = tmp_path / "work"
    root.mkdir()
    path = root / "a（原文件）.md"
    path.write_bytes(b"edited")
    await links.upsert_link(
        str(path), "same", "file", "task", local_hash="old", cloud_name="a.md", cloud_parent_token="root"
    )
    member = DriveFile(
        name="b.md" if kind == "renamed" else "a.md",
        type="shortcut" if kind == "shortcut" else "file",
        token="same",
        parent_token="root",
    )
    drive = SimpleNamespace(
        list_files=AsyncMock(return_value=DriveFileList(files=[member] if kind != "missing" else []))
    )
    uploader = SimpleNamespace(publish_snapshot=AsyncMock())
    runner = SyncTaskRunner(link_service=links)
    with pytest.raises(RuntimeError):
        await runner._upload_file(
            task(root, sync_mode="bidirectional"), SyncTaskStatus("task"), path, uploader, drive
        )
    uploader.publish_snapshot.assert_not_awaited()


async def test_failed_backup_aborts_before_schema_changes(tmp_path, monkeypatch):
    db = tmp_path / "needs_upgrade.db"
    url = f"sqlite+aiosqlite:///{db.as_posix()}"
    original = sqlite3.connect
    with original(db) as conn:
        conn.execute("CREATE TABLE sync_meta(key TEXT PRIMARY KEY,value TEXT)")
        conn.execute("INSERT INTO sync_meta VALUES('schema_version','14')")

    def deny_backup(path, *args, **kwargs):
        if ".pre-v" in str(path):
            raise sqlite3.OperationalError("disk is full")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", deny_backup)
    with pytest.raises(RuntimeError, match="备份失败"):
        await init_db(url)
    with original(db) as conn:
        assert conn.execute("SELECT value FROM sync_meta").fetchone() == ("14",)
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("sync_meta",)
        ]


async def test_pending_legacy_docx_stops_parent_delete(tmp_path, links):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_sync_runner import FakeTombstoneService

    from src.services.sync_runner_state import SyncTaskStatus

    root = tmp_path / "work"
    root.mkdir()
    path = root / "folder"
    await links.upsert_link(str(path), "parent", "folder", "task")
    await links.upsert_link(str(path / "old.md"), "child", "docx", "task", review_pending=True)
    requests = FakeTombstoneService()
    await requests.create_or_refresh(
        task_id="task",
        local_path=str(path),
        cloud_token="parent",
        cloud_type="folder",
        source="local",
        reason="synthetic",
        expire_at=0,
    )
    runner = SyncTaskRunner(link_service=links, tombstone_service=requests)
    drive = SimpleNamespace(delete_file=AsyncMock())
    await runner._process_pending_deletes(
        task=task(root, sync_mode="bidirectional", delete_policy="strict"),
        status=SyncTaskStatus("task"),
        drive_service=drive,
        known_cloud_tokens={"parent", "child"},
    )
    drive.delete_file.assert_not_awaited()
    assert (await links.get_by_local_path(str(path / "old.md"))).review_pending


async def test_full_manifest_11208_order_does_not_change_ownership(tmp_path):
    from src.services.download_manifest import DownloadManifest

    sync_task = task(tmp_path)
    runner = SyncTaskRunner()

    def plan(order):
        manifest = DownloadManifest(lambda n, folder: runner._build_download_candidate(sync_task, n, folder))
        try:
            for i in order:
                kind = "docx" if i % 2 else "file"
                name = f"Sample {i // 2}" + (".md" if kind == "file" else "")
                manifest.add(node(f"synthetic{i}", name, kind), Path("."))
            manifest.plan_markdown([])
            for batch in manifest.batches():
                for seq, n, folder in batch:
                    item = manifest.assign(seq, runner._build_download_candidate(sync_task, n, folder))
                    manifest.consider(seq, item, True, lambda a, b: a)
            result = {c.effective_token: c.target_path.name for c in manifest.candidates()}
            assert not manifest.blocked and len(result) == len(set(result.values())) == 11208
            assert all(result[f"synthetic{i}"] == f"Sample {i // 2}.md" for i in range(0, 11208, 2))
            return result
        finally:
            manifest.close()

    assert plan(range(11208)) == plan(reversed(range(11208)))
