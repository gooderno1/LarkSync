from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_legacy_file_bindings import (
    Docs,
    PaginatedDrive,
    isolated_links,  # noqa: F401
    node,
    run,
    task,
)
from test_sync_runner import FakeFileDownloader, FakeTranscoder

from src.services.drive_service import DriveFile, DriveFileList, DriveNode
from src.services.file_workspace import FileWorkspace
from src.services.legacy_documents import LegacyDocuments
from src.services.sync_runner import SyncTaskRunner, SyncTaskStatus
from src.services.transfer_guard import fingerprint

pytestmark = pytest.mark.asyncio


async def test_ignored_natural_must_not_delete_alias(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    files = [node("raw", "A.md", "file"), node("online", "A", "docx")]
    t = task(root, delete_policy="strict")
    await run(links, t, files)
    alias = root / "A（在线文档）.md"
    assert alias.exists()
    t.ignored_subpaths = ["A.md"]
    await run(links, t, files)
    assert alias.exists() and (await links.get_by_local_path(str(alias)))


async def test_placeholder_must_not_replace_same_revision(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    text = "# original\nexample sheet_token: old\n[page](report.pdf#page=11)"
    path.write_text(text, encoding="utf-8")
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1700000000,
        cloud_revision="base|r=11",
        cloud_name="A",
    )
    await run(links, task(root), [node("id", "A", "docx")])
    assert path.read_text(encoding="utf-8") == text


async def test_shortcut_must_not_replace_direct_member(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    path.write_text("original")
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1,
        cloud_revision="base|r=10",
        cloud_name="A",
        cloud_parent_token="root",
    )
    shortcut = DriveNode(
        token="shortcut_id",
        name="A",
        type="shortcut",
        modified_time="1700000000",
        parent_token="root",
        shortcut_info={"target_type": "docx", "target_token": "id"},
    )
    result = await run(links, task(root), [shortcut])
    assert path.read_text() == "original" and result.failed_files == 0
    assert result.protected_files == 1 and result.state == "needs_review"


class Projector:
    async def to_markdown(self, token, blocks, *, base_dir=None, link_map=None):
        (base_dir / "assets").mkdir(exist_ok=True)
        (base_dir / "assets" / "a.png").write_bytes(b"same illustrated content")
        return "![figure](assets/a.png)"


@pytest.mark.parametrize("action", ["verify", "cloud"])
async def test_no_docx_reupload_after_review_of_unchanged_resources(tmp_path, links, action):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    if action == "verify":
        path.write_text(await Projector().to_markdown("id", [], base_dir=root))
    else:
        path.write_text("old")
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1,
        cloud_revision="base",
        cloud_name="A",
        cloud_parent_token="root",
        review_pending=True,
    )
    t = task(root, sync_mode="bidirectional")
    ws = FileWorkspace(t, links)
    row = (await ws.search("", 0, 30))["items"][0]
    bound = await ws.resolve(row.path, row.binding)
    docs = Docs()
    docs.replace_document_content = AsyncMock(side_effect=RuntimeError("forbid write"))
    legacy = LegacyDocuments(ws, docs, Projector())
    preview = await legacy.inspect(bound, {"id": path})
    review = await legacy.inspect(
        bound, {"id": path}, action=action, proof=preview.proof, mtime=1700000000, cloud_name="A"
    )
    assert review.verified
    drive = SimpleNamespace(
        list_files=AsyncMock(
            return_value=DriveFileList(
                files=[
                    DriveFile(
                        token="id", name="A", type="docx", modified_time="1700000000", parent_token="root"
                    )
                ]
            )
        )
    )
    runner = SyncTaskRunner(link_service=links)
    status = SyncTaskStatus("task")
    try:
        await runner._upload_path(t, status, path, docs, None, drive, None)
    except RuntimeError as e:
        if str(e) != "forbid write":
            raise
    docs.replace_document_content.assert_not_awaited()


def complete_drive(files):
    drive = PaginatedDrive(files)
    drive.list_files = AsyncMock(
        return_value=DriveFileList(files=[DriveFile.model_validate(f.model_dump()) for f in files])
    )
    return drive


async def test_local_confirmation_no_false_success_stale_blocks(tmp_path, links):
    from src.services.markdown_blocks import hash_block, split_markdown_blocks
    from src.services.sync_block_service import BlockStateItem, SyncBlockService

    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    path.write_text("# local")
    files = [node("id", "A", "docx")]
    docs = Docs()
    docs.get_root_block = AsyncMock(return_value=({"block_id": "id", "children": ["first"]}, None))
    docs.insert_markdown_block = AsyncMock(return_value=1)
    docs.delete_children = AsyncMock()
    docs.replace_document_content = AsyncMock()
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1,
        cloud_revision="base",
        cloud_parent_token="root",
        review_pending=True,
    )
    old = BlockStateItem(
        fingerprint(path),
        str(path),
        "id",
        0,
        hash_block(split_markdown_blocks(path.read_text())[0]),
        1,
        1.0,
        1.0,
    )
    await SyncBlockService().replace_blocks(str(path), "id", [old])
    t = task(root, sync_mode="bidirectional")
    t.update_mode = "auto"
    ws = FileWorkspace(t, links)
    row = (await ws.search("", 0, 30))["items"][0]
    bound = await ws.resolve(row.path, row.binding)
    legacy = LegacyDocuments(ws, docs, FakeTranscoder())
    preview = await legacy.inspect(bound, {"id": path})
    assert preview.current_hash != preview.selected_hash
    review = await legacy.inspect(
        bound, {"id": path}, action="local", proof=preview.proof, mtime=1700000000, cloud_name="A"
    )
    assert review.verified
    runner = SyncTaskRunner(
        link_service=links,
        docx_service=docs,
        drive_service=complete_drive(files),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
    )
    runner.queue_local_change(t.id, path)
    await runner.run_task(t)
    status = runner.get_status(t.id)
    row = await links.get_by_local_path(str(path))
    writes = sum(
        f.await_count
        for f in [docs.replace_document_content, docs.insert_markdown_block, docs.delete_children]
    )
    assert writes > 0 or (status.uploaded_files == 0 and row.local_hash != fingerprint(path))


async def test_bidirectional_first_verify_no_upload(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    path.write_text(await Projector().to_markdown("id", [], base_dir=root))
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1,
        cloud_revision="base",
        cloud_parent_token="root",
        review_pending=True,
    )
    docs = Docs()
    docs.replace_document_content = AsyncMock(side_effect=RuntimeError("forbid write"))
    runner = SyncTaskRunner(
        link_service=links,
        docx_service=docs,
        drive_service=complete_drive([node("id", "A", "docx")]),
        transcoder=Projector(),
        file_downloader=FakeFileDownloader(),
    )
    t = task(root, sync_mode="bidirectional")
    await runner.run_task(t)
    assert runner.get_status(t.id).failed_files == 0
    docs.replace_document_content.assert_not_awaited()


async def test_md_renamed_to_txt_no_second_path(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    path.write_bytes(b"data")
    await links.upsert_link(
        str(path),
        "id",
        "file",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1,
        cloud_name="A.md",
        cloud_parent_token="root",
    )
    status = await run(links, task(root), [node("id", "B.txt", "file")])
    rows = await links.list_by_task("task")
    assert len(rows) == 1 and not (root / "B.txt").exists() and status.failed_files == 0
    assert status.protected_files == 1 and status.state == "needs_review"


async def test_editing_alias_of_excluded_object_does_not_upload(tmp_path, links):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "A（原文件）.md"
    path.write_bytes(b"local edit")
    await links.upsert_link(
        str(path),
        "id",
        "file",
        "task",
        local_hash="previous",
        local_size=10,
        cloud_name="A.md",
        cloud_parent_token="root",
    )
    t = task(root, sync_mode="bidirectional", ignored_subpaths=["A.md"])
    uploader = SimpleNamespace(publish_snapshot=AsyncMock(side_effect=RuntimeError("forbid write")))
    runner = SyncTaskRunner(link_service=links)
    try:
        await runner._upload_path(
            t,
            SyncTaskStatus("task"),
            path,
            Docs(),
            uploader,
            complete_drive([node("id", "A.md", "file")]),
            None,
        )
    except RuntimeError:
        pass
    uploader.publish_snapshot.assert_not_awaited()


async def test_legacy_cloud_adoption_respects_resource_direction(tmp_path, links):
    from src.services.sync_path_mode import PathSyncRule

    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    path.write_text("old")
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1,
        cloud_parent_token="root",
        review_pending=True,
    )
    t = task(
        root,
        sync_mode="bidirectional",
        path_sync_rules=[PathSyncRule(path="assets", kind="folder", sync_mode="upload_only")],
    )
    ws = FileWorkspace(t, links)
    row = (await ws.search("", 0, 30))["items"][0]
    bound = await ws.resolve(row.path, row.binding)
    svc = LegacyDocuments(ws, Docs(), Projector())
    preview = await svc.inspect(bound, {"id": path})
    try:
        await svc.inspect(
            bound, {"id": path}, action="cloud", proof=preview.proof, mtime=1700000000, cloud_name="A"
        )
    except RuntimeError:
        pass
    assert (
        not (root / "assets" / "a.png").exists()
        and path.read_text() == "old"
        and (await links.get_by_local_path(str(path))).review_pending
    )


@pytest.mark.parametrize("mode", ["download_only", "upload_only", "ignored", "bidirectional"])
async def test_resource_scope_at_first_verify(tmp_path, links, mode):
    from src.services.sync_path_mode import PathSyncRule

    root = tmp_path / "work"
    root.mkdir()
    path = root / "A.md"
    path.write_text(await Projector().to_markdown("id", [], base_dir=root))
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash=fingerprint(path),
        cloud_mtime=1,
        cloud_revision="base",
        cloud_parent_token="root",
        review_pending=True,
    )
    docs = Docs()
    docs.replace_document_content = AsyncMock(side_effect=RuntimeError("unexpected rewrite"))
    runner = SyncTaskRunner(
        link_service=links,
        docx_service=docs,
        drive_service=complete_drive([node("id", "A", "docx")]),
        transcoder=Projector(),
        file_downloader=FakeFileDownloader(),
    )
    t = task(root, sync_mode="bidirectional")
    if mode == "ignored":
        t.ignored_subpaths = ["assets"]
    else:
        t.path_sync_rules = [PathSyncRule(path="assets", kind="folder", sync_mode=mode)]
    await runner.run_task(t)
    docs.replace_document_content.assert_not_awaited()
    assert runner.get_status(t.id).state == "success"
    assert runner.get_status(t.id).failed_files == 0
