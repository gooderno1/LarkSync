"""Regression cases independently reproduced during the data-safety review."""

import os
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from src.services.conflict_resolution_service import (
    ConflictResolutionError,
    ConflictResolutionService,
)
from src.services.conflict_service import ConflictItem
from src.services.docx_revision import write_session
from src.services.docx_service import ConvertResult, DocxService
from src.services.drive_service import DriveFile, DriveFileList, DriveNode
from src.services.feishu_client import FeishuClient
from src.services.file_uploader import UploadResult
from src.services.markdown_blocks import split_markdown_blocks
from src.services.sync_block_service import BlockStateItem
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_path_mode import PathSyncRule
from src.services.sync_runner import SyncTaskRunner, SyncTaskStatus, hash_block
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import (
    history_dir,
    install_download,
    publish_mirror,
    upload_snapshot,
)
from test_native_safety import digest, make_task
from test_sync_runner_upload_new_doc import (
    FakeBlockService,
    FakeDocxService,
    FakeDriveService,
    FakeFileUploader,
    FakeLinkService,
    FakeMirrorDriveService,
)

pytestmark = pytest.mark.asyncio


async def test_unknown_import_must_preserve_source(tmp_path):
    path = tmp_path / "note.md"
    path.write_text("abc")
    runner = SyncTaskRunner(link_service=FakeLinkService())
    drive = FakeDriveService([])
    imp = N(
        create_import_task=AsyncMock(return_value=N(ticket="job")),
        wait_for_result=AsyncMock(side_effect=TimeoutError("uncertain")),
    )
    await runner._markdown_cloud_doc_service.import_markdown_doc(
        task=make_task(tmp_path),
        status=SyncTaskStatus("sync"),
        path=path,
        parent_token="folder",
        file_uploader=FakeFileUploader(),
        drive_service=drive,
        import_task_service=imp,
        record_event=lambda *args: None,
    )
    assert not drive.deleted


async def test_dont_delete_unowned_mirrors(tmp_path):
    runner = SyncTaskRunner(link_service=FakeLinkService())
    drive = FakeMirrorDriveService()
    folder = runner._cloud_folder_service
    folder.find_md_mirror_parent_no_create = AsyncMock(return_value="folder")
    folder.list_files_all = AsyncMock(
        return_value=[N(name="note.md", type="file", token=t) for t in ("other", "old")]
    )
    if hasattr(runner, "_cleanup_md_mirror_copy"):
        await runner._cleanup_md_mirror_copy(
            task=make_task(tmp_path), local_path=tmp_path / "note.md", drive_service=drive
        )
    assert not drive.deleted


@pytest.mark.parametrize("failed,success", [(1, 0), (0, 0)])
async def test_failed_or_skipped_conflict_not_resolved(tmp_path, failed, success):
    p = tmp_path / "note.md"
    p.write_bytes(b"mine")
    conflict = ConflictItem("id", str(p), "doc", digest(b"mine"), digest(b"old"), 10000, 9000, None, None, 1)
    link = SyncLinkItem(str(p), "doc", "docx", "sync", 9, local_hash=digest(b"old"))
    service = N(get_conflict=AsyncMock(return_value=conflict), resolve=AsyncMock())
    resolver = ConflictResolutionService(
        conflict_service=service,
        link_service=N(get_by_local_path=AsyncMock(return_value=link)),
        task_service=N(get_task=AsyncMock(return_value=make_task(tmp_path))),
    )
    runner = N(
        run_conflict_download=AsyncMock(
            return_value=SyncTaskStatus(
                "sync", failed_files=failed, completed_files=success, state="failed" if failed else "success"
            )
        )
    )
    try:
        await resolver.resolve_conflict("id", "use_cloud", runner=runner)
    except ConflictResolutionError:
        pass
    assert not service.resolve.called


async def test_partial_empty_insert_must_stop_before_delete(tmp_path):
    p = tmp_path / "note.md"
    p.write_text("new")
    block = FakeBlockService()
    block.storage[(str(p), "doc")] = [
        BlockStateItem(digest(b"old"), str(p), "doc", 0, hash_block("old"), 1, 1, 1)
    ]
    r = SyncTaskRunner(link_service=FakeLinkService())
    r._block_service = block
    doc = DocxService(client=N())
    doc.get_root_block = AsyncMock(return_value=({"block_id": "root", "children": ["old"]}, []))
    doc._content_write_service._convert_markdown_with_images = AsyncMock(return_value=ConvertResult([], []))
    doc._content_write_service._list_blocks = AsyncMock(
        return_value=[{"block_id": "root", "children": ["old"]}]
    )
    doc.delete_children = AsyncMock()
    try:
        await r._apply_block_update(
            task=make_task(tmp_path),
            docx_service=doc,
            document_id="doc",
            markdown="new",
            base_path=str(tmp_path),
            file_path=p,
            status=SyncTaskStatus("sync"),
            force=False,
        )
    except RuntimeError:
        pass
    assert not doc.delete_children.called


async def test_unverified_legacy_upload_must_not_adopt_current_revision(tmp_path):
    p = tmp_path / "note.md"
    p.write_text("new")
    links = FakeLinkService()
    links.links[str(p)] = SyncLinkItem(
        str(p), "doc", "docx", "sync", 1, local_hash=digest(b"old"), cloud_revision="doc@1", cloud_mtime=1
    )
    r = SyncTaskRunner(link_service=links)
    r._block_service = FakeBlockService()
    r._resolve_cloud_parent = AsyncMock(return_value="folder")
    r._sync_markdown_mirror_copy = AsyncMock()
    doc = FakeDocxService()
    doc.read_revision = AsyncMock(return_value=29)
    try:
        await r._upload_markdown(
            make_task(tmp_path, sync_mode="upload_only"),
            SyncTaskStatus("sync"),
            p,
            doc,
            None,
            FakeDriveService([]),
            None,
        )
    except RuntimeError:
        pass
    assert not doc.replace_calls


async def test_same_revision_mutation_receipt_is_ambiguous():
    response = N(
        raise_for_status=lambda: None, json=lambda: {"code": 0, "data": {"document_revision_id": 10}}
    )
    doc = DocxService(client=N(request_with_retry=AsyncMock(return_value=response)))
    doc.read_revision = AsyncMock(return_value=10)
    with pytest.raises(RuntimeError):
        async with write_session(doc, "doc", "doc@1|r=10"):
            await doc.delete_children("doc", "root", 0, 1)


async def test_late_editor_write_should_be_preserved(tmp_path, monkeypatch):
    target = tmp_path / "note"
    stage = tmp_path / "stage"
    target.write_bytes(b"v0")
    stage.write_bytes(b"v1")
    from src.services import transfer_guard as guard

    method = "_replace_with_backup" if hasattr(guard, "_replace_with_backup") else "replace"
    instance = guard if method != "replace" else os
    replace = getattr(instance, method)

    def concurrent_replace(src, dst, *args):
        if Path(dst) == target:
            target.write_bytes(b"edit")
        return replace(src, dst, *args)

    monkeypatch.setattr(instance, method, concurrent_replace)
    try:
        install_download("sync", target, stage, digest(b"v0"), baseline=digest(b"v0"))
    except RuntimeError:
        pass
    preserved = [target.read_bytes()] + [
        p.read_bytes() for p in history_dir("sync", target).glob("*") if p.is_file()
    ]
    assert b"edit" in preserved


async def test_upload_only_missing_folder_not_adopted_for_delete(tmp_path):
    links = FakeLinkService()
    runner = SyncTaskRunner(link_service=links)
    task = make_task(
        tmp_path,
        delete_policy="strict",
        path_sync_rules=[PathSyncRule(path="remote", kind="folder", sync_mode="upload_only")],
    )
    node = DriveNode(token="other", name="remote", type="folder", parent_token="folder", modified_time="30")
    marker = AsyncMock(return_value=N(created=True))
    runner._delete_sync_service._tombstone_service = N(create_or_refresh=marker)
    await runner._sync_cloud_folder_links(task, [(node, Path("remote"))])
    await runner._enqueue_missing_local_deletes(task=task, status=SyncTaskStatus("sync"))
    assert not marker.called


@pytest.mark.parametrize("scan", [None, {"unrelated"}])
async def test_stale_cloud_tombstone_preserves_local_edits(tmp_path, scan):
    links = FakeLinkService()
    runner = SyncTaskRunner(link_service=links)
    task = make_task(tmp_path, delete_policy="strict")
    path = tmp_path / "note.txt"
    path.write_bytes(b"mine")
    links.links[str(path)] = SyncLinkItem(str(path), "doc", "file", "sync", 1, local_hash=digest(b"old"))
    marker = N(
        id="old", source="cloud", local_path=str(path), cloud_token="doc", cloud_type="file", task_id="sync"
    )
    runner._delete_sync_service._tombstone_service = N(
        list_pending=AsyncMock(return_value=[marker]), mark_status=AsyncMock()
    )
    runner._delete_sync_service._block_service = FakeBlockService()
    await runner._process_pending_deletes(
        task=task, status=SyncTaskStatus("sync"), drive_service=FakeDriveService([]), known_cloud_tokens=scan
    )
    assert path.exists() and path.read_bytes() == b"mine"


async def test_deleted_cloud_token_not_bound_to_path_cannot_trigger_delete(tmp_path):
    links = FakeLinkService()
    runner = SyncTaskRunner(link_service=links)
    task = make_task(tmp_path, delete_policy="strict")
    path = tmp_path / "note.txt"
    links.links[str(path)] = SyncLinkItem(str(path), "new", "file", "sync", 1, local_hash=digest(b"new"))
    marker = N(
        id="old", source="local", local_path=str(path), cloud_token="other", cloud_type="file", task_id="sync"
    )
    runner._delete_sync_service._tombstone_service = N(
        list_pending=AsyncMock(return_value=[marker]), mark_status=AsyncMock()
    )
    runner._delete_sync_service._block_service = FakeBlockService()
    drive = FakeDriveService([])
    await runner._process_pending_deletes(
        task=task, status=SyncTaskStatus("sync"), drive_service=drive, known_cloud_tokens=None
    )
    assert not drive.deleted and str(path) in links.links


async def test_missing_placeholder_cannot_succeed(tmp_path):
    p = tmp_path / "a.pdf"
    p.write_bytes(b"pdf")
    doc = DocxService(client=N())
    doc.convert_markdown = AsyncMock(
        return_value=ConvertResult(
            ["root"],
            [
                {
                    "block_type": 2,
                    "block_id": "root",
                    "text": {"elements": [{"text_run": {"content": "body"}}]},
                }
            ],
        )
    )
    doc.read_revision = AsyncMock(return_value=10)
    with pytest.raises(RuntimeError):
        async with write_session(doc, "doc", "doc@1|r=10"):
            await doc.convert_markdown_with_images(
                "body [attachment](a.pdf#page=3)", "doc", base_path=tmp_path
            )


async def test_first_import_with_attachment_not_confirmed_without_upload(tmp_path):
    p = tmp_path / "note.md"
    p.write_text("body [attachment](a.pdf#page=3)")
    (tmp_path / "a.pdf").write_bytes(b"pdf")
    links = FakeLinkService()
    doc = FakeDocxService()
    doc.read_revision = AsyncMock(return_value=10)
    runner = SyncTaskRunner(link_service=links)
    runner._block_service = FakeBlockService()
    runner._create_cloud_doc_for_markdown = AsyncMock(
        return_value=(SyncLinkItem(str(p), "doc", "docx", "sync", 1), True)
    )
    runner._resolve_cloud_parent = AsyncMock(return_value="folder")
    runner._sync_markdown_mirror_copy = AsyncMock()
    status = SyncTaskStatus("sync")
    await runner._upload_markdown(
        make_task(tmp_path), status, p, doc, FakeFileUploader(), FakeDriveService([]), None, create_document=True
    )
    assert doc.replace_calls or not status.completed_files


async def test_unchanged_body_changed_resource_not_recorded_without_update(tmp_path):
    p = tmp_path / "note.md"
    p.write_text("body [attachment](a.pdf#page=3)")
    q = tmp_path / "a.pdf"
    q.write_bytes(b"old")
    links = FakeLinkService()
    runner = SyncTaskRunner(link_service=links)
    runner._block_service = FakeBlockService()
    body = digest(p.read_bytes())
    links.links[str(p)] = SyncLinkItem(
        str(p),
        "doc",
        "docx",
        "sync",
        1,
        local_hash=body,
        cloud_revision="doc@1|r=10",
        cloud_mtime=1,
        local_resource_signature=runner._calculate_local_resource_signature(p.read_text(), tmp_path),
    )
    runner._block_service.storage[(str(p), "doc")] = [
        BlockStateItem(body, str(p), "doc", 0, hash_block(p.read_text()), 1, 1, 1)
    ]
    q.write_bytes(b"new bytes")
    doc = FakeDocxService()
    doc.root_children = ["a"]
    doc.read_revision = AsyncMock(return_value=10)
    runner._resolve_cloud_parent = AsyncMock(return_value="folder")
    runner._sync_markdown_mirror_copy = AsyncMock()
    runner._fetch_linked_cloud_mtime = AsyncMock(return_value=1)
    task = make_task(tmp_path)
    task.update_mode = "auto"
    status = SyncTaskStatus("sync")
    with pytest.raises(RuntimeError,match="未取得新修订"):
        await runner._upload_markdown(task, status, p, doc, FakeFileUploader(), FakeDriveService([]), None)
    assert (doc.replace_calls or doc.inserted_blocks) and not status.completed_files
    assert links.links[str(p)].cloud_revision=="doc@1|r=10"


async def test_wrong_first_mirror_receipt_not_adopted(tmp_path):
    path = tmp_path / "same.md"
    path.write_bytes(b"v1")
    existing = [N(token="other", type="file", name=path.name)]
    sender = N(publish_snapshot=AsyncMock(return_value=UploadResult("other", digest(b"v1"))))
    try:
        with upload_snapshot(path):
            await publish_mirror("sync", path, sender, "folder", existing)
    except RuntimeError:
        pass
    assert not (history_dir("sync", path) / ".mirror.json").exists()


@pytest.mark.parametrize("missing", ["image", "file", "block"])
async def test_partial_remote_structure_does_not_advance_binding(tmp_path, missing):
    links = FakeLinkService()
    r = SyncTaskRunner(link_service=links)
    p = tmp_path / "a.md"
    p.write_bytes(b"complete")
    links.links[str(p)] = SyncLinkItem(
        str(p),
        "doc",
        "docx",
        "sync",
        1,
        local_hash=digest(b"complete"),
        cloud_revision="doc@1|r=10",
        cloud_mtime=1,
    )
    blocks = [
        {"block_type": 1, "block_id": "doc", "children": ["b", "c"]},
        {"block_type": 2, "block_id": "b", "text": {"elements": [{"text_run": {"content": "partial"}}]}},
    ]
    if missing != "block":
        blocks.append({"block_type": 27 if missing == "image" else 23, "block_id": "c", missing: {}})
    doc = DocxService(client=N())
    doc.read_revision = AsyncMock(return_value=11)
    doc._request_json = AsyncMock(return_value={"code": 0, "data": {"items": blocks, "has_more": False}})
    tr = DocxTranscoder(downloader=N(), file_downloader=N(), assets_root=tmp_path)
    status = SyncTaskStatus("sync")
    await r._download_orchestration_service._download_candidate(
        task=make_task(tmp_path),
        status=status,
        candidate=N(
            target_dir=tmp_path,
            target_path=p,
            mtime=50,
            node=N(parent_token="folder"),
            effective_type="docx",
            effective_token="doc",
        ),
        runtime=N(link_service=links, docx_service=doc, transcoder=tr),
        persisted=links.links[str(p)],
        link_map={},
        force_paths=None,
        allow_cloud_writes=True,
    )
    assert p.read_bytes() == b"complete" and not status.completed_files and not links.calls


async def test_legacy_mtime_even_when_cloud_listed_not_valid_revision(tmp_path):
    p = tmp_path / "note.md"
    p.write_text("new")
    links = FakeLinkService()
    links.links[str(p)] = SyncLinkItem(
        str(p),
        "doc",
        "docx",
        "sync",
        1,
        local_hash=digest(b"old"),
        cloud_revision="doc@1",
        cloud_mtime=1,
        cloud_parent_token="folder",
    )
    r = SyncTaskRunner(link_service=links)
    r._block_service = FakeBlockService()
    r._resolve_cloud_parent = AsyncMock(return_value="folder")
    r._sync_markdown_mirror_copy = AsyncMock()
    doc = FakeDocxService()
    doc.read_revision = AsyncMock(return_value=29)
    drive = FakeDriveService(
        [DriveFileList(files=[DriveFile(name="note", type="docx", token="doc", modified_time="1")])]
    )
    try:
        await r._upload_markdown(
            make_task(tmp_path, sync_mode="upload_only"), SyncTaskStatus("sync"), p, doc, None, drive, None
        )
    except RuntimeError:
        pass
    assert not doc.replace_calls


async def test_unmutated_preflight_not_permanently_poisoned(tmp_path):
    p = tmp_path / "note.md"
    p.write_text("new")
    r = SyncTaskRunner(link_service=FakeLinkService())
    r._block_service = FakeBlockService()
    doc = FakeDocxService()
    drive = FakeDriveService(
        [DriveFileList(files=[DriveFile(name="note", type="docx", token="doc", modified_time="1")])]
    )
    sender = FakeFileUploader()
    await r._upload_markdown(make_task(tmp_path), SyncTaskStatus("sync"), p, doc, sender, drive, None, create_document=True)
    assert not sender.calls
    assert not (history_dir("sync", p) / ".docx.pending").exists()


async def test_missing_folder_page_cursor_not_treated_complete(tmp_path):
    drive = FakeDriveService([DriveFileList(files=[], has_more=True, next_page_token=None)])
    r = SyncTaskRunner(link_service=FakeLinkService())
    with pytest.raises(RuntimeError):
        await r._list_files_all(drive, "folder")


async def test_uncertain_docx_patch_not_replayed():
    client = FeishuClient(auth_service=N(), max_retries=2)
    client.request = AsyncMock(side_effect=[N(status_code=502), N(status_code=200)])
    client._sleep_backoff = AsyncMock()
    result = await client.request_with_retry(
        "PATCH",
        "https://example.invalid/open-apis/docx/v1/documents/doc/blocks/table",
        params={"document_revision_id": 10},
        json={"insert_table_row": {"row_index": -1}},
    )
    assert result.status_code == 502 and client.request.await_count == 1


@pytest.mark.parametrize("protection", ["direction", "ignored", "allowed"])
async def test_cross_resource_task_policy(tmp_path, protection):
    p = tmp_path / "note.md"
    q = tmp_path / "elsewhere" / "attached.pdf"
    q.parent.mkdir()
    q.write_bytes(b"test")
    p.write_text("[attachment](elsewhere/attached.pdf)")
    opts = {}
    if protection == "direction":
        opts = dict(
            sync_mode="download_only",
            path_sync_rules=[PathSyncRule(path="note.md", kind="file", sync_mode="upload_only")],
        )
    if protection == "ignored":
        opts = dict(ignored_subpaths=["elsewhere"])
    task = make_task(tmp_path, **opts)
    links = FakeLinkService()
    links.links[str(p)] = SyncLinkItem(
        str(p),
        "doc",
        "docx",
        "sync",
        1,
        local_hash=digest(b"old"),
        cloud_revision="doc@1|r=10",
        cloud_mtime=1,
        cloud_parent_token="folder",
    )
    r = SyncTaskRunner(link_service=links)
    r._block_service = FakeBlockService()
    r._resolve_cloud_parent = AsyncMock(return_value="folder")
    r._sync_markdown_mirror_copy = AsyncMock()
    r._fetch_linked_cloud_mtime = AsyncMock(return_value=1)
    uploads = FakeFileUploader()
    revision = 10

    async def req(method, url, **kw):
        nonlocal revision
        if method == "GET" and url.endswith("/doc"):
            data = {"document": {"document_id": "doc", "revision_id": revision}}
        elif method == "GET" and url.endswith("/blocks"):
            data = {"items": [{"block_type": 1, "block_id": "doc", "children": []}]}
        elif method == "POST" and url.endswith("/convert"):
            data = {
                "first_level_block_ids": ["a"],
                "blocks": [
                    {
                        "block_id": "a",
                        "block_type": 2,
                        "text": {"elements": [{"text_run": {"content": kw["json"]["content"]}}]},
                    }
                ],
            }
        elif method == "POST" and url.endswith("/children"):
            revision += 1
            data = {"document_revision_id": revision, "children": [{"block_id": "created", "block_type": 23}]}
        elif method == "PATCH" and url.endswith("/created"):
            revision += 1
            data = {"document_revision_id": revision}
        else:
            raise AssertionError((method, url))
        return N(raise_for_status=lambda: None, json=lambda: dict(code=0, data=data))

    doc = DocxService(
        client=N(request_with_retry=req), file_uploader=uploads, base_url="https://example.invalid"
    )
    seen = uploads.calls
    status = SyncTaskStatus("sync")
    try:
        await r._upload_path(task, status, p, doc, FakeFileUploader(), FakeDriveService([]), None)
    except RuntimeError:
        pass
    if protection == "allowed":
        assert seen and status.completed_files
    else:
        assert not seen and not status.completed_files


async def test_partial_body_edit_and_changed_attachment_not_same_block(tmp_path):
    p = tmp_path / "note.md"
    q = tmp_path / "a.pdf"
    q.write_bytes(b"old")
    before = "old\n\n[attachment](a.pdf#page=3)"
    after = "new\n\n[attachment](a.pdf#page=3)"
    p.write_text(after)
    links = FakeLinkService()
    runner = SyncTaskRunner(link_service=links)
    runner._block_service = FakeBlockService()
    body = digest(before.encode())
    sig = runner._calculate_local_resource_signature(before, tmp_path)
    links.links[str(p)] = SyncLinkItem(
        str(p),
        "doc",
        "docx",
        "sync",
        1,
        local_hash=body,
        cloud_revision="doc@1|r=10",
        cloud_mtime=1,
        local_resource_signature=sig,
        resource_sync_revision="doc@1|r=10",
    )
    runner._block_service.storage[(str(p), "doc")] = [
        BlockStateItem(body, str(p), "doc", i, hash_block(block), 1, 1, 1)
        for i, block in enumerate(split_markdown_blocks(before))
    ]
    q.write_bytes(b"new")
    doc = FakeDocxService()
    doc.root_children = ["a", "b"]
    doc.read_revision = AsyncMock(return_value=10)
    runner._resolve_cloud_parent = AsyncMock(return_value="folder")
    runner._sync_markdown_mirror_copy = AsyncMock()
    runner._fetch_linked_cloud_mtime = AsyncMock(return_value=1)
    task = make_task(tmp_path)
    task.update_mode = "partial"
    status = SyncTaskStatus("sync")
    try:
        await runner._upload_markdown(task, status, p, doc, FakeFileUploader(), FakeDriveService([]), None)
    except RuntimeError:
        pass
    assert (
        not status.completed_files
        or doc.replace_calls
        or any("a.pdf" in text for text, idx in doc.inserted_blocks)
    )


async def test_ambiguous_subfolder_listing_cannot_create_new_folder(tmp_path):
    drive = FakeMirrorDriveService()
    drive._responses = [DriveFileList(files=[], has_more=True, next_page_token=None)]
    runner = SyncTaskRunner(link_service=FakeLinkService())
    try:
        await runner._resolve_cloud_parent(make_task(tmp_path), tmp_path / "existing" / "note.md", drive)
    except RuntimeError:
        pass
    assert not drive.created_folders
