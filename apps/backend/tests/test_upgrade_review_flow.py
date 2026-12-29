"""v1.3.1: a review can change a baseline, never a user's bytes or a remote object."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from src.services.drive_service import DriveFileList, DriveNode
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_path_mode import PathSyncRule
from src.services.sync_runner import SyncTaskRunner, _merge_synced_link_map
from src.services.transfer_guard import fingerprint
from test_legacy_file_bindings import Docs, isolated_links, node, task  # noqa: F401
from test_legacy_review_regressions import complete_drive
from test_sync_runner import FakeFileDownloader, FakeTranscoder

pytestmark = pytest.mark.asyncio


def upload_task(root: Path, scope="task"):
    if scope == "task":
        return task(root, sync_mode="upload_only")
    rule = PathSyncRule(path="A.md", kind="file", sync_mode="upload_only")
    return task(root, sync_mode="bidirectional", path_sync_rules=[rule])


async def pending_file(links, root, body=b"# id"):
    root.mkdir(exist_ok=True)
    path = root / "A.md"
    path.write_bytes(body)
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash="a" * 64,
        local_size=10,
        local_mtime=3,
        cloud_parent_token="root",
        cloud_mtime=5,
        cloud_revision="old",
        review_pending=True,
    )
    return path


def new_runner(links, drive, *, docs=None, projector=None):
    docs = docs or Docs()
    docs.replace_document_content = AsyncMock(side_effect=AssertionError("no automatic cloud overwrite"))
    docs.delete_children = AsyncMock(side_effect=AssertionError("no delete"))
    runner = SyncTaskRunner(
        link_service=links,
        drive_service=drive,
        docx_service=docs,
        transcoder=projector or FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
    )
    runner._upload_file = AsyncMock(side_effect=AssertionError("no unrelated upload"))
    runner._sync_markdown_mirror_copy = AsyncMock(side_effect=AssertionError("no mirror"))
    return runner


@pytest.mark.parametrize("scope", ["task", "file"])
@pytest.mark.parametrize("same", [True, False])
async def test_first_upload_read_only_review_preserves_both_sides(tmp_path, links, scope, same):
    root = tmp_path / "work"
    body = b"# id" if same else b"[file](a.pdf#page=8)"
    path = await pending_file(links, root, body)
    stamp = path.stat().st_mtime_ns
    drive = complete_drive([node("id", "A", "docx")])
    docs = Docs()
    docs.list_blocks = AsyncMock(return_value=[])
    runner = new_runner(links, drive, docs=docs)
    await runner.run_task(upload_task(root, scope))
    status = runner.get_status("task")
    assert not status.failed_files and not status.conflict_files, status.last_error
    assert status.state == ("success" if same else "needs_review")
    assert status.review_files == int(not same)
    assert any(e.status == ("reviewed" if same else "review_required") for e in status.last_files)
    after = await links.get_by_local_path(str(path))
    assert after.review_pending != same
    assert after.local_hash == (fingerprint(path) if same else "a" * 64)
    assert after.cloud_token == "id" and after.cloud_type == "docx"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (body, stamp)
    assert list(root.iterdir()) == [path]
    docs.list_blocks.assert_awaited_once()
    docs.replace_document_content.assert_not_awaited()
    docs.delete_children.assert_not_awaited()
    runner._upload_file.assert_not_awaited()
    runner._sync_markdown_mirror_copy.assert_not_awaited()


@pytest.mark.parametrize("cause", ["moved", "network", "edit", "empty"])
async def test_review_requires_fresh_evidence_and_preserves_real_failures(tmp_path, links, cause):
    root = tmp_path / "work"
    path = await pending_file(links, root)
    drive = complete_drive([node("id", "A", "docx")])
    docs = Docs()
    if cause == "moved":
        drive.list_files.side_effect = [drive.list_files.return_value, DriveFileList(files=[])]
    if cause == "network":
        docs.list_blocks = AsyncMock(side_effect=TimeoutError("network timeout"))

    class Projection(FakeTranscoder):
        async def to_markdown(self, *args, **kwargs):
            if cause == "edit":
                path.write_bytes(b"concurrent")
            return "" if cause == "empty" else "# id"

    runner = new_runner(links, drive, docs=docs, projector=Projection())
    await runner.run_task(upload_task(root))
    status = runner.get_status("task")
    assert (await links.get_by_local_path(str(path))).review_pending
    assert path.read_bytes() == (b"concurrent" if cause == "edit" else b"# id")
    assert status.failed_files or status.review_files
    if cause in ("network", "empty"):
        assert status.failed_files == 1 and status.state == "failed"
        assert not any(e.status == "reviewed" for e in status.last_files)
    if cause == "network":
        docs.list_blocks.assert_awaited_once()
    docs.replace_document_content.assert_not_awaited()


@pytest.mark.parametrize("kind, suffix", [("docx", ".md"), ("file", ".pdf"), ("sheet", ".xlsx")])
@pytest.mark.parametrize("other", ["A", "Z"])
async def test_prior_alias_sort_order_never_controls_current_owner(tmp_path, links, kind, suffix, other):
    root = tmp_path / "w"
    root.mkdir()
    for dirname in (other, "B"):
        local = root / dirname / ("sample" + suffix)
        local.parent.mkdir()
        local.write_bytes(b"saved")
        await links.upsert_link(
            str(local),
            "one",
            kind,
            "task",
            cloud_parent_token="parent",
            local_hash=fingerprint(local),
            cloud_mtime=12,
        )
    drive = complete_drive([])

    async def scan(*args, on_file, **kwargs):
        on_file(
            DriveNode(
                name="sample" if kind != "file" else "sample.pdf",
                type=kind,
                token="one",
                parent_token="parent",
                modified_time="13",
            ),
            ("B",),
        )
        return drive._tree

    drive.scan_folder = scan
    runner = new_runner(links, drive)
    seen = []

    async def selected(**kwargs):
        seen.append(
            (
                kwargs["candidate"].target_path,
                kwargs["persisted"].local_path,
                kwargs["link_map"].get("one"),
            )
        )

    runner._download_orchestration_service._download_candidate = selected
    await runner.run_task(task(root))
    status = runner.get_status("task")
    expected = root / "B" / ("sample" + suffix)
    assert not status.failed_files and not status.review_files, status.last_error
    assert seen == [(expected, str(expected), expected)]
    assert (root / other / expected.name).read_bytes() == b"saved"


async def test_unseen_duplicate_cannot_be_selected_as_reference_by_order(tmp_path):
    rows = []
    for dirname in ["a", "b"]:
        path = tmp_path / dirname / "test.md"
        path.parent.mkdir()
        path.write_bytes(b"test")
        rows.append(SyncLinkItem(str(path), "same", "docx", "task", 0))
    for order in (rows, rows[::-1]):
        assert _merge_synced_link_map({}, order) == {}
        assert _merge_synced_link_map({"same": tmp_path / "canonical.md"}, order) == {
            "same": tmp_path / "canonical.md"
        }


async def test_review_counts_survive_restart_and_do_not_make_problems(tmp_path, links):
    import src.api  # noqa: F401 - initialize API models in production order
    from src.db.session import get_session_maker
    from src.services.sync_run_service import SyncRunService
    from src.services.sync_task_diagnostics_service import (
        build_run_counts,
        run_summary_from_item,
    )

    service = SyncRunService(get_session_maker())
    await service.finish_run(
        run_id="needs",
        task_id="task",
        trigger_source="scheduled_download",
        state="needs_review",
        started_at=5,
        finished_at=7,
        last_event_at=6,
        total_files=4,
        completed_files=0,
        failed_files=0,
        skipped_files=1,
        uploaded_files=0,
        downloaded_files=0,
        deleted_files=0,
        conflict_files=0,
        delete_pending_files=0,
        delete_failed_files=0,
        last_error=None,
        review_files=3,
        protected_files=2,
    )
    latest = (await service.list_latest_by_tasks(["task"]))["task"]
    assert latest == await service.get_run("needs")
    summary = run_summary_from_item(item=latest, live_status=None)
    assert summary.state == "needs_review" and summary.problem_count == 0
    assert summary.counts.processed == 4
    assert (summary.counts.review, summary.counts.protected) == (3, 2)
    fallback = build_run_counts(
        event_counts={"reviewed": 1, "review_required": 1, "identity_review": 2, "needs_review": 1},
        status=None,
    )
    assert fallback == summary.counts


@pytest.mark.parametrize("source", ["local", "cloud"])
@pytest.mark.parametrize("folder", [False, True])
async def test_alias_prevents_inferred_deletion_of_file_or_parent(tmp_path, links, source, folder):
    from types import SimpleNamespace

    from src.services.sync_runner_state import SyncTaskStatus
    from test_sync_runner import FakeTombstoneService

    root = tmp_path / "work"
    root.mkdir()
    sub = root / "old"
    child = sub / "A.pdf"
    if source == "cloud":
        sub.mkdir()
        child.write_bytes(b"safe")
    await links.upsert_link(str(sub), "old", "folder", "task")
    await links.upsert_link(str(child), "id", "file", "task", local_hash=fingerprint(child))
    await links.upsert_link(str(root / "alias.pdf"), "id", "file", "task")
    to_delete = sub if folder else child
    requests = FakeTombstoneService()
    await requests.create_or_refresh(
        task_id="task",
        local_path=str(to_delete),
        cloud_token="old" if folder else "id",
        cloud_type="folder" if folder else "file",
        source=source,
        reason="test",
        expire_at=0,
    )
    runner = SyncTaskRunner(link_service=links, tombstone_service=requests)
    drive = SimpleNamespace(delete_file=AsyncMock())
    await runner._process_pending_deletes(
        task=task(root, sync_mode="bidirectional", delete_policy="strict"),
        status=SyncTaskStatus("task"),
        drive_service=drive,
        known_cloud_tokens={"id"} if source == "local" else set(),
    )
    drive.delete_file.assert_not_awaited()
    assert (await links.get_by_local_path(str(child))).cloud_token == "id"
    if source == "cloud":
        assert child.read_bytes() == b"safe"
    assert not await runner._delete_sync_service.has_pending_tombstones("task")


@pytest.mark.parametrize("kind,suffix", [("docx", ".md"), ("file", ".pdf")])
async def test_two_live_direct_members_never_elect_a_winner_across_pages(tmp_path, links, kind, suffix):
    root = tmp_path / "work"
    root.mkdir()
    drive = complete_drive([])
    name = "same" if kind == "docx" else "same.pdf"

    async def scan(*args, on_file, **kwargs):
        on_file(node("id", name, kind), ("b",))
        for i in range(256):
            on_file(node("other" + str(i), "unselected" + str(i) + ".pdf", "file"), ())
        on_file(node("id", name, kind), ("a",))
        return drive._tree

    drive.scan_folder = scan
    runner = new_runner(links, drive)
    seen = []

    async def selected(**kwargs):
        seen.append(kwargs["candidate"].effective_token)
        assert "id" not in kwargs["link_map"]

    runner._download_orchestration_service._download_candidate = selected
    await runner.run_task(task(root))
    status = runner.get_status("task")
    assert status.protected_files == 2 and status.failed_files == 0
    assert len(seen) == 256 and "id" not in seen
    assert not (root / "a" / ("same" + suffix)).exists()


async def test_one_run_one_read_and_only_sandboxed_resources(tmp_path, links):
    from src.services.sync_path_mode import allows_resource_download

    root = tmp_path / "work"
    path = await pending_file(links, root, b"![test](assets/test.png)")
    (root / "assets").mkdir()
    asset = root / "assets" / "test.png"
    asset.write_bytes(b"local")

    class Resources(FakeTranscoder):
        async def to_markdown(self, token, blocks, *, base_dir, link_map):
            target = base_dir / "assets" / "test.png"
            assert not target.is_relative_to(root)
            assert allows_resource_download(target)
            assert not allows_resource_download(asset)
            assert not allows_resource_download(base_dir / "ignored" / "x.txt")
            target.parent.mkdir()
            target.write_bytes(b"remote")
            return path.read_text()

    for mode in ("upload_only", "bidirectional"):
        docs = Docs()
        docs.list_blocks = AsyncMock(return_value=[])
        runner = new_runner(
            links, complete_drive([node("id", "A", "docx")]), docs=docs, projector=Resources()
        )
        runner._iter_local_files = lambda task: iter([path])
        await runner.run_task(task(root, sync_mode=mode, ignored_subpaths=["ignored"]))
        status = runner.get_status("task")
        assert status.state == "needs_review" and status.review_files == 1, status.last_error
        assert status.failed_files == status.conflict_files == 0
        assert asset.read_bytes() == b"local"
        docs.list_blocks.assert_awaited_once()
        assert (await links.get_by_local_path(str(path))).review_pending


async def test_title_match_cannot_authorize_stale_sibling(tmp_path, links):
    from src.services.file_workspace import FileWorkspace, IdentityChanged

    root = tmp_path / "work"
    root.mkdir()
    exact = root / "A.md"
    alias = root / "A（在线文档）.md"
    for f in (exact, alias):
        f.write_bytes(b"original")
        await links.upsert_link(
            str(f), "id", "docx", "task", cloud_name="A", cloud_parent_token="root", review_pending=True
        )
    ws = FileWorkspace(task(root), links)
    drive = complete_drive([node("id", "A", "docx")])
    for f in (exact, alias):
        row = ws.row(await links.get_by_local_path(str(f)))
        bound = await ws.resolve(row.path, row.binding)
        if f == alias:
            with pytest.raises(IdentityChanged):
                await ws.member(drive, bound)
        else:
            assert (await ws.member(drive, bound))[1].token == "id"
    await links.delete_by_local_path(str(exact))
    assert (await ws.member(drive, bound))[1].token == "id"


async def test_uploads_moved_member_is_protection_and_unavailable_service_still_fails(tmp_path, links):
    from types import SimpleNamespace

    root = tmp_path / "work"
    root.mkdir()
    path = root / "a.pdf"
    path.write_bytes(b"edited")
    await links.upsert_link(str(path), "id", "file", "task", local_hash="old", cloud_parent_token="root")
    uploader = SimpleNamespace(publish_snapshot=AsyncMock())
    for error in (False, True):
        drive = complete_drive([node("id", "different.pdf", "file")])
        if error:
            drive.list_files.side_effect = TimeoutError("timed out")
        runner = SyncTaskRunner(
            link_service=links, drive_service=drive, file_uploader=uploader, docx_service=Docs()
        )
        await runner.run_task(upload_task(root))
        status = runner.get_status("task")
        assert status.protected_files == int(not error) and status.failed_files == int(error)
        assert status.state == ("failed" if error else "needs_review")
        uploader.publish_snapshot.assert_not_awaited()


async def test_replaced_binding_cannot_be_acknowledged_by_a_late_review(tmp_path, links):
    from src.services.file_workspace import FileWorkspace, IdentityChanged
    from src.services.legacy_documents import LegacyDocuments

    root = tmp_path / "work"
    f = await pending_file(links, root)
    ws = FileWorkspace(task(root), links)
    row = ws.row(await links.get_by_local_path(str(f)))
    bound = await ws.resolve(row.path, row.binding)
    original = links.upsert_link

    async def race(**kwargs):
        await links.delete_by_local_path(str(f))
        await original(str(f), "new", "docx", "task", local_hash="new-hash")
        return await original(**kwargs)

    links.upsert_link = race
    with pytest.raises(IdentityChanged):
        await LegacyDocuments(ws, Docs(), FakeTranscoder()).inspect(
            bound,
            {},
            action="verify",
            mtime=111,
            cloud_name="A",
        )
    after = await links.get_by_local_path(str(f))
    assert after.cloud_token == "new" and after.local_hash == "new-hash"


async def test_force_paths_do_not_override_pending_differences(tmp_path, links):
    root = tmp_path / "work"
    path = await pending_file(links, root, b"important")
    drive = complete_drive([node("id", "A", "docx")])
    runner = new_runner(links, drive)
    t = upload_task(root)
    status = runner.get_status("task")
    status.trigger_source = "conflict_resolution"
    await runner._upload_markdown(t, status, path, Docs(), AsyncMock(), drive, AsyncMock(), force=True)
    assert status.review_files == 1 and status.failed_files == 0
    assert (
        path.read_bytes() == b"important" and (await links.get_by_local_path(str(path))).review_pending
    )


@pytest.mark.parametrize("mode", ["upload_only", "bidirectional"])
async def test_ambiguous_alias_cannot_clear_pending(tmp_path, links, mode):
    root = tmp_path / "w"
    path = await pending_file(links, root)
    files = [node("id", "A", "docx"), node("id", "A-old", "docx")]
    drive = complete_drive(files)
    pages = drive.list_files.return_value.files

    async def paged(*args, page_token=None, **kwargs):
        if not page_token:
            return DriveFileList(files=pages[:1], has_more=True, next_page_token="page2")
        return DriveFileList(files=pages[1:])

    drive.list_files = paged
    runner = new_runner(links, drive)
    await runner.run_task(task(root, sync_mode=mode))
    status = runner.get_status("task")
    result = await links.get_by_local_path(str(path))
    assert result.review_pending, (
        mode,
        status.state,
        status.protected_files,
        [i.status for i in status.last_files],
    )


async def test_reconcile_verified_cannot_be_written_again(tmp_path, links):
    from types import SimpleNamespace

    root = tmp_path / "w"
    path = await pending_file(links, root)
    drive = complete_drive([node("id", "A", "docx")])
    docs = Docs()
    docs.r = 11

    async def revision(token):
        return docs.r

    docs.read_revision = revision

    async def scan(*args, on_file, **kwargs):
        on_file(node("id", "A", "docx", 1700000000 + docs.r), ())
        docs.r += 1
        return drive._tree

    drive.scan_folder = scan

    class Projection(FakeTranscoder):
        async def to_markdown(self, *args, **kwargs):
            return "# id" if docs.r == 12 else "# remote new"

    from src.services.drive_service import DriveFile

    async def live(*args, **kwargs):
        return DriveFileList(
            files=[
                DriveFile.model_validate(node("id", "A", "docx", 1700000000 + docs.r - 1).model_dump())
            ]
        )

    drive.list_files = live
    runner = new_runner(links, drive, docs=docs, projector=Projection())
    runner._task_service = SimpleNamespace(mark_task_run=AsyncMock())
    await runner.run_task(task(root, sync_mode="bidirectional"))
    status = runner.get_status("task")
    assert path.read_bytes() == b"# id", (
        status.state,
        status.downloaded_files,
        [i.status for i in status.last_files],
    )


async def test_delete_renamed_must_be_identity_review(tmp_path, links):
    from src.services.sync_runner_state import SyncTaskStatus
    from test_sync_runner import FakeTombstoneService

    root = tmp_path / "w"
    root.mkdir()
    path = root / "A.pdf"
    await links.upsert_link(
        str(path), "id", "file", "task", cloud_name="A.pdf", cloud_parent_token="root"
    )
    drive = complete_drive([node("id", "B.pdf", "file")])
    drive.delete_file = AsyncMock()
    requests = FakeTombstoneService()
    await requests.create_or_refresh(
        task_id="task",
        local_path=str(path),
        cloud_token="id",
        cloud_type="file",
        source="local",
        reason="audit",
        expire_at=0,
    )
    runner = SyncTaskRunner(link_service=links, tombstone_service=requests)
    status = SyncTaskStatus("task")
    await runner._process_pending_deletes(
        task=task(root, sync_mode="bidirectional", delete_policy="strict"),
        status=status,
        drive_service=drive,
        known_cloud_tokens={"id"},
    )
    drive.delete_file.assert_not_awaited()
    assert status.protected_files == 1 and status.delete_failed_files == 0, (
        [i.status for i in status.last_files],
        status.outcome(),
    )
    assert requests.marked[-1][1] == "cancelled"


@pytest.mark.parametrize("has_local", [True, False])
async def test_mapped_attachment_requires_evidence(tmp_path, links, has_local):
    from types import SimpleNamespace

    from src.services.transcoder import DocxTranscoder

    root = tmp_path / "w"
    path = await pending_file(links, root, b"[A.pdf](A.pdf)")
    attachment = root / "A.pdf"
    if has_local:
        attachment.write_bytes(b"local-not-cloud")
    await links.upsert_link(str(attachment), "asset", "file", "task", cloud_parent_token="root")
    drive = complete_drive([node("id", "A", "docx"), node("asset", "A.pdf", "file")])
    docs = Docs()
    docs.list_blocks = AsyncMock(
        return_value=[
            {"block_id": "root", "block_type": 1, "children": ["f"]},
            {
                "block_id": "f",
                "block_type": 23,
                "parent_id": "root",
                "file": {"token": "asset", "name": "A.pdf"},
            },
        ]
    )

    async def download(file_token, target_dir, file_name, mtime):
        (target_dir / file_name).write_bytes(b"remote-verified-bytes")

    filedl = SimpleNamespace(download=AsyncMock(side_effect=download))
    assetdl = SimpleNamespace(download=AsyncMock(side_effect=OSError("missing")))
    projector = DocxTranscoder(file_downloader=filedl, downloader=assetdl)
    runner = new_runner(links, drive, docs=docs, projector=projector)
    runner._iter_local_files = lambda t: iter([path])
    await runner.run_task(task(root, sync_mode="upload_only", delete_policy="off"))
    status = runner.get_status("task")
    assert (await links.get_by_local_path(str(path))).review_pending, (
        has_local,
        status.state,
        filedl.download.await_count,
        [i.status for i in status.last_files],
    )
    assert status.review_files == 1 and not status.failed_files
    assert filedl.download.await_count == 1


async def test_same_job_cloud_missing_must_not_delete_just_reviewed(tmp_path, links):
    from types import SimpleNamespace

    root = tmp_path / "w"
    path = await pending_file(links, root)
    drive = complete_drive([node("id", "A", "docx")])
    drive.called = False

    async def scan(*args, on_file, **kwargs):
        if not drive.called:
            on_file(node("id", "A", "docx"), ())
        drive.called = True
        return drive._tree

    drive.scan_folder = scan
    runner = new_runner(links, drive)
    runner._task_service = SimpleNamespace(mark_task_run=AsyncMock())
    await runner.run_task(task(root, sync_mode="download_only", delete_policy="strict"))
    status = runner.get_status("task")
    assert path.exists() and path.read_bytes() == b"# id"
    assert not status.deleted_files and not status.delete_pending_files


async def test_manual_preview_upload_only_attachment(tmp_path, links):
    from types import SimpleNamespace

    from src.services.file_workspace import FileWorkspace
    from src.services.legacy_documents import LegacyDocuments
    from src.services.transcoder import DocxTranscoder

    root = tmp_path / "w"
    path = await pending_file(links, root, b"[A.pdf](attachments/A.pdf)")
    docs = Docs()
    docs.list_blocks = AsyncMock(
        return_value=[
            {"block_id": "root", "block_type": 1, "children": ["f"]},
            {
                "block_id": "f",
                "block_type": 23,
                "parent_id": "root",
                "file": {"token": "asset", "name": "A.pdf"},
            },
        ]
    )

    async def download(file_token, target_dir, file_name, mtime):
        (target_dir / file_name).write_bytes(b"cloud-only")

    filedl = SimpleNamespace(download=AsyncMock(side_effect=download))
    assetdl = SimpleNamespace(download=AsyncMock(side_effect=OSError("missing")))
    projector = DocxTranscoder(file_downloader=filedl, downloader=assetdl)
    ws = FileWorkspace(upload_task(root), links)
    row = ws.row(await links.get_by_local_path(str(path)))
    bound = await ws.resolve(row.path, row.binding)
    review = await LegacyDocuments(ws, docs, projector).inspect(
        bound, {"id": path}, action=None, mtime=1700000000, cloud_name="A"
    )
    assert not review.resources_match and not review.can_download
    assert not (root / "attachments").exists()


@pytest.mark.parametrize("mode", ["upload_only", "download_only"])
async def test_missing_pending_must_not_report_success(tmp_path, links, mode):
    root = tmp_path / "w"
    path = await pending_file(links, root)
    if mode == "upload_only":
        path.unlink()
        drive = complete_drive([node("id", "A", "docx")])
    else:
        drive = complete_drive([])
    drive.delete_file = AsyncMock()
    runner = new_runner(links, drive)
    await runner.run_task(task(root, sync_mode=mode, delete_policy="strict"))
    status = runner.get_status("task")
    drive.delete_file.assert_not_awaited()
    assert (await links.get_by_local_path(str(path))).review_pending
    assert status.state == "needs_review", (mode, status.state, [i.status for i in status.last_files])


async def test_unchanged_review_on_both_sides_counts_one_report(tmp_path, links):
    root = tmp_path / "w"
    await pending_file(links, root, b"# wrong")
    drive = complete_drive([node("id", "A", "docx")])
    runner = new_runner(links, drive)
    await runner.run_task(task(root, sync_mode="bidirectional"))
    status = runner.get_status("task")
    assert status.review_files == 1 and status.total_files == 1, (
        status.total_files,
        status.review_files,
        status.skipped_files,
    )


async def test_v16_upgrade_history_kept_idempotent(tmp_path):
    import sqlite3

    from src.db.session import CURRENT_SCHEMA_VERSION, dispose_engines, get_session_maker, init_db
    from src.services.sync_run_service import SyncRunService

    db = tmp_path / "legacy.db"
    url = f"sqlite+aiosqlite:///{db.as_posix()}"
    await init_db(url)
    service = SyncRunService(get_session_maker(url))
    await service.finish_run(
        run_id="h1",
        task_id="task",
        trigger_source="manual",
        state="failed",
        started_at=1,
        finished_at=2,
        last_event_at=2,
        total_files=2,
        completed_files=1,
        failed_files=1,
        skipped_files=0,
        uploaded_files=1,
        downloaded_files=0,
        deleted_files=0,
        conflict_files=0,
        delete_pending_files=0,
        delete_failed_files=0,
        last_error="synthetic",
    )
    await dispose_engines()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE sync_meta SET value='16' WHERE key='schema_version'")
        conn.execute("ALTER TABLE sync_runs DROP COLUMN review_files")
        conn.execute("ALTER TABLE sync_runs DROP COLUMN protected_files")
    await init_db(url)
    await init_db(url)
    service = SyncRunService(get_session_maker(url))
    row = await service.get_run("h1")
    assert (row.failed_files, row.review_files, row.protected_files, row.last_error) == (
        1,
        0,
        0,
        "synthetic",
    )
    copies = list(tmp_path.glob(f"legacy.db.pre-v{CURRENT_SCHEMA_VERSION}-*.bak"))
    assert len(copies) == 1
    with sqlite3.connect(copies[0]) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert conn.execute("SELECT value FROM sync_meta WHERE key='schema_version'").fetchone() == (
            "16",
        )
        assert conn.execute(
            "SELECT failed_files,last_error FROM sync_runs WHERE run_id='h1'"
        ).fetchone() == (1, "synthetic")
    await dispose_engines()


async def test_history_fallback_does_not_double_failure(tmp_path, links):
    import src.api  # noqa: F401
    from src.services.sync_event_store import SyncEventRecord
    from src.services.sync_task_diagnostics_service import (
        build_run_summary,
        run_summary_from_item,
    )

    root = tmp_path / "w"
    await pending_file(links, root, b"# difference")
    other = root / "bad.md"
    other.write_bytes(b"bad")
    await links.upsert_link(
        str(other), "bad", "docx", "task", cloud_parent_token="root", review_pending=True
    )
    docs = Docs()

    async def listed(token):
        if token == "bad":
            raise TimeoutError("timeout")
        return []

    docs.list_blocks = listed
    drive = complete_drive([node("id", "A", "docx"), node("bad", "bad", "docx")])
    runner = new_runner(links, drive, docs=docs)
    await runner.run_scheduled_download(task(root))
    status = runner.get_status("task")
    assert (status.review_files, status.failed_files, status.state) == (1, 1, "failed")
    latest = (await runner._run_service.list_latest_by_tasks(["task"]))["task"]
    normal = run_summary_from_item(item=latest)
    records = [
        SyncEventRecord(e.timestamp, "task", "task", e.status, e.path, e.message, latest.run_id)
        for e in status.last_files
    ]
    fallback = build_run_summary(run_id=latest.run_id, records=records)
    assert (normal.counts, normal.problem_count) == (fallback.counts, fallback.problem_count), (
        normal.counts.failed,
        normal.problem_count,
        fallback.counts.failed,
        fallback.problem_count,
        [i.status for i in status.last_files],
    )


async def test_pending_moved_child_blocks_deleting_remote_parent(tmp_path, links):
    from src.services.drive_service import DriveFile
    from src.services.sync_runner_state import SyncTaskStatus
    from test_sync_runner import FakeTombstoneService

    root = tmp_path / "w"
    await pending_file(links, root, b"# original")
    deleted_dir = root / "empty"
    await links.upsert_link(str(deleted_dir), "folder", "folder", "task", cloud_parent_token="root")
    folder = node("folder", "empty", "folder")
    moved = node("id", "A", "docx")
    moved.parent_token = "folder"
    drive = complete_drive([folder])

    async def list_by_parent(parent, *args, **kwargs):
        return DriveFileList(
            files=[DriveFile.model_validate((folder if parent == "root" else moved).model_dump())]
        )

    drive.list_files = list_by_parent
    drive.delete_file = AsyncMock()
    requests = FakeTombstoneService()
    await requests.create_or_refresh(
        task_id="task",
        local_path=str(deleted_dir),
        cloud_token="folder",
        cloud_type="folder",
        source="local",
        reason="audit",
        expire_at=0,
    )
    runner = SyncTaskRunner(link_service=links, tombstone_service=requests)
    status = SyncTaskStatus("task")
    await runner._process_pending_deletes(
        task=task(root, sync_mode="upload_only", delete_policy="strict"),
        status=status,
        drive_service=drive,
        known_cloud_tokens={"id", "folder"},
    )
    assert not drive.delete_file.await_count, (
        drive.delete_file.await_args,
        [i.status for i in status.last_files],
    )


@pytest.mark.parametrize("shortcut_first", [True, False])
async def test_scan_live_shortcut_folder_never_supplants_direct(tmp_path, links, shortcut_first):
    from src.services.drive_service import DriveFile, DriveFileList, DriveService

    root = tmp_path / "w"
    root.mkdir()
    shortcut = DriveFile(
        token="shortcut",
        name="Via",
        type="shortcut",
        parent_token="root",
        shortcut_info={"target_token": "folder", "target_type": "folder"},
    )
    folder = DriveFile(token="folder", name="Direct", type="folder", parent_token="root")
    child = DriveFile(
        token="id", name="A", type="docx", parent_token="folder", modified_time="1700000000"
    )

    class FakeScan(DriveService):
        def __init__(self):
            pass

        async def list_files(self, parent, *args, **kwargs):
            if parent == "root":
                return DriveFileList(files=[shortcut, folder] if shortcut_first else [folder, shortcut])
            return DriveFileList(files=[child])

    runner = new_runner(links, FakeScan())
    await runner.run_task(task(root, sync_mode="download_only", delete_policy="off"))
    status = runner.get_status("task")
    assert (root / "Direct" / "A.md").exists() and not (root / "Via" / "A.md").exists(), (
        status.state,
        [i.status for i in status.last_files],
        [x.relative_to(root).as_posix() for x in root.rglob("*.md")],
    )


async def test_parent_must_be_committed_after_successful_review(tmp_path, links):
    root = tmp_path / "w"
    root.mkdir()
    path = root / "A.md"
    path.write_bytes(b"# id")
    await links.upsert_link(str(path), "id", "docx", "task", review_pending=True)
    runner = new_runner(links, complete_drive([node("id", "A", "docx")]))
    await runner.run_task(upload_task(root))
    after = await links.get_by_local_path(str(path))
    assert not after.review_pending and after.cloud_parent_token == "root", (
        after.review_pending,
        after.cloud_parent_token,
    )


async def test_revision_during_resource_hash_must_not_commit_new_asset(tmp_path, links, monkeypatch):
    root = tmp_path / "w"
    path = await pending_file(links, root, b"![A](assets/A.png)")
    asset = root / "assets" / "A.png"
    asset.parent.mkdir()
    asset.write_bytes(b"cloud")

    class Projector(FakeTranscoder):
        async def to_markdown(self, token, blocks, *, base_dir, link_map):
            (base_dir / "assets").mkdir()
            (base_dir / "assets" / "A.png").write_bytes(b"cloud")
            return path.read_text()

    runner = new_runner(links, complete_drive([node("id", "A", "docx")]), projector=Projector())
    runner._iter_local_files = lambda t: iter([path])
    original = SyncTaskRunner._calculate_local_resource_signature

    def edit_before_signature(text, base):
        asset.write_bytes(b"edited")
        return original(text, base)

    monkeypatch.setattr(
        SyncTaskRunner, "_calculate_local_resource_signature", staticmethod(edit_before_signature)
    )
    await runner.run_task(upload_task(root))
    after = await links.get_by_local_path(str(path))
    status = runner.get_status("task")
    assert after.review_pending or after.local_resource_signature != original(path.read_text(), root), (
        status.state,
        [e.status for e in status.last_files],
        asset.read_bytes(),
    )


async def test_nested_shortcut_defers_to_direct_on_later_page(tmp_path, links):
    from src.services.drive_service import DriveFile, DriveService

    class Scan(DriveService):
        def __init__(self):
            self.reads = []

        async def list_files(self, parent, *args, page_token=None, **kwargs):
            self.reads.append((parent, page_token))
            if parent == "root" and not page_token:
                return DriveFileList(
                    files=[DriveFile(token="branch", type="folder", name="first")],
                    has_more=True,
                    next_page_token="last",
                )
            if parent == "branch":
                return DriveFileList(
                    files=[
                        DriveFile(
                            token="s",
                            name="via",
                            type="shortcut",
                            shortcut_info={"target_type": "folder", "target_token": "canonical"},
                        )
                    ]
                )
            if parent == "root":
                return DriveFileList(files=[DriveFile(token="canonical", type="folder", name="direct")])
            return DriveFileList(
                files=[DriveFile(token="x", type="file", name="sample.txt", parent_token="canonical")]
            )

    drive = Scan()
    seen = []
    await drive.scan_folder(
        "root", on_file=lambda node, parts: seen.append((node.name, parts, node.via_shortcut))
    )
    assert seen == [("sample.txt", ("direct",), False)]
    assert drive.reads.count(("canonical", None)) == 1


@pytest.mark.parametrize("edited", [True, False])
async def test_mapped_attachment_cross_directory_gets_second_byte_check(tmp_path, links, edited):
    from types import SimpleNamespace

    from src.services.transcoder import DocxTranscoder

    root = tmp_path / "w"
    path = await pending_file(links, root, b"[A.pdf](refs/A.pdf)")
    attachment = root / "refs" / "A.pdf"
    attachment.parent.mkdir()
    attachment.write_bytes(b"file")
    await links.upsert_link(str(attachment), "asset", "file", "task", cloud_parent_token="folder")
    drive = complete_drive([node("id", "A", "docx")])
    docs = Docs()
    docs.list_blocks = AsyncMock(
        return_value=[
            {"block_id": "r", "block_type": 1, "children": ["f"]},
            {
                "block_id": "f",
                "block_type": 23,
                "parent_id": "r",
                "file": {"token": "asset", "name": "A.pdf"},
            },
        ]
    )

    async def download(file_token, target_dir, file_name, mtime):
        (target_dir / file_name).write_bytes(
            b"edited" if edited and files.download.await_count > 1 else b"file"
        )

    files = SimpleNamespace(download=AsyncMock(side_effect=download))
    projector = DocxTranscoder(
        file_downloader=files, downloader=SimpleNamespace(download=AsyncMock(side_effect=OSError()))
    )
    runner = new_runner(links, drive, docs=docs, projector=projector)
    runner._iter_local_files = lambda t: iter([path])
    await runner.run_task(upload_task(root))
    assert (await links.get_by_local_path(str(path))).review_pending == edited
    assert files.download.await_count == 2 and attachment.read_bytes() == b"file"
    assert runner.get_status("task").state == ("needs_review" if edited else "success")


@pytest.mark.parametrize("scope", ["folder", "file"])
async def test_renamed_upload_only_child_never_reports_complete(tmp_path, links, scope):
    root = tmp_path / "work"
    parent = root / "Upload"
    parent.mkdir(parents=True)
    path = parent / "A.md"
    path.write_bytes(b"local")
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        cloud_parent_token="u",
        cloud_name="A",
        review_pending=True,
    )
    drive = complete_drive([])

    async def scan(*args, on_file=None, **kwargs):
        if on_file:
            on_file(
                DriveNode(token="id", type="docx", name="B", parent_token="u", modified_time="11"),
                ("Upload",),
            )
        return drive._tree

    drive.scan_folder = scan
    runner = new_runner(links, drive)
    rule = PathSyncRule(
        path="Upload" if scope == "folder" else "Upload/A.md", kind=scope, sync_mode="upload_only"
    )
    await runner.run_task(task(root, sync_mode="bidirectional", path_sync_rules=[rule]))
    status = runner.get_status("task")
    assert status.state == "needs_review" and status.failed_files == 0
    protected = [e for e in status.last_files if e.status == "identity_review"]
    assert len(protected) == 1 and protected[0].path == str(path)
    assert (await links.get_by_local_path(str(path))).review_pending
    assert not (parent / "B.md").exists()
