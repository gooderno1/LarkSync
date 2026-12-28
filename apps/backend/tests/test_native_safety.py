from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from src.services.docx_block_create_service import DocxBlockCreateService
from src.services.file_uploader import FileUploadError
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_runner import SyncTaskRunner
from src.services.sync_runner_state import SyncTaskStatus
from src.services.sync_task_service import SyncTaskItem
from test_sync_runner_upload_new_doc import (
    FakeBlockService,
    FakeDriveService,
    FakeLinkService,
)


def make_task(path, **options):
    return SyncTaskItem(
        id="sync",
        name="case",
        local_path=str(path),
        cloud_folder_token="folder",
        cloud_folder_name=None,
        base_path=None,
        enabled=True,
        created_at=1,
        updated_at=1,
        sync_mode=options.pop("sync_mode", "bidirectional"),
        update_mode="full",
        **options,
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.asyncio
async def test_edit_during_publication_cannot_mix_source_and_finish_stat(tmp_path, monkeypatch):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "data"))
    path = tmp_path / "a.md"
    path.write_bytes(b"v1")
    os.utime(path, (100, 100))
    links = FakeLinkService()
    links.links[str(path)] = SyncLinkItem(str(path), "doc", "docx", "sync", 1, local_hash=digest(b"v0"))
    runner = SyncTaskRunner(link_service=links)
    runner._block_service = FakeBlockService()
    seen = []

    async def replace(_, text, **kwargs):
        seen.append(text)
        path.write_bytes(b"version two")

    runner._rebuild_block_state = AsyncMock()
    runner._resolve_cloud_parent = AsyncMock(return_value="folder")
    runner._fetch_linked_cloud_mtime = AsyncMock(return_value=1)

    async def mirror(**kw):
        from src.services.transfer_guard import source_for

        seen.append(source_for(kw["path"]).read_text())

    runner._sync_markdown_mirror_copy = mirror
    await runner._upload_markdown(
        make_task(tmp_path, sync_mode="upload_only", md_sync_mode="enhanced"),
        SyncTaskStatus("sync"),
        path,
        SimpleNamespace(replace_document_content=replace),
        None,
        FakeDriveService([]),
        None,
    )
    row = links.links[str(path)]
    assert (row.local_hash, row.local_size, row.local_mtime) == (digest(b"v1"), 2, 100)
    assert seen == ["v1", "v1"] and path.read_bytes() == b"version two"
    assert str(path) in runner._pending_uploads["sync"]


@pytest.mark.asyncio
async def test_failed_attachment_propagates_instead_of_marking_doc_complete(tmp_path):
    service = object.__new__(DocxBlockCreateService)
    service._file_uploader = SimpleNamespace(upload_file=AsyncMock(side_effect=FileUploadError("rejected")))
    service._file_parent_type = "docx_file"
    service._service_error_cls = RuntimeError
    with pytest.raises(RuntimeError, match="附件"):
        await service._upload_created_files(
            created=[{"block_id": "child", "block_type": 23}],
            file_uploads=[(0, tmp_path / "dummy.pdf")],
            document_id="doc",
            user_id_type="open_id",
        )
    with pytest.raises(RuntimeError, match="图片"):
        await service._upload_created_images(
            created=[], image_uploads=[(0, tmp_path / "img.png")], document_id="doc", user_id_type="open_id"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "during", "forced", "unknown"])
async def test_local_edits_cannot_be_overwritten(tmp_path, monkeypatch, when):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "vault"))
    target = tmp_path / "work" / "data.md"
    target.parent.mkdir()
    target.write_bytes(b"mine" if when != "during" else b"base")
    os.utime(target, (10, 10))
    link = SyncLinkItem(
        str(target),
        "cloud",
        "file",
        "sync",
        10,
        local_hash=digest(b"base"),
        local_size=4,
        local_mtime=10,
        cloud_mtime=10,
    )
    links = FakeLinkService()
    if when != "unknown":
        links.links[str(target)] = link
    runner = SyncTaskRunner(link_service=links)

    async def download(**kwargs):
        if when == "during":
            target.write_bytes(b"mine")
            os.utime(target, (10, 10))
        (kwargs["target_dir"] / kwargs["file_name"]).write_bytes(b"remote")

    status = SyncTaskStatus("sync")
    await runner._download_orchestration_service._download_candidate(
        task=make_task(target.parent),
        status=status,
        candidate=SimpleNamespace(
            target_dir=target.parent,
            target_path=target,
            mtime=50,
            node=SimpleNamespace(parent_token="folder"),
            effective_type="file",
            effective_token="cloud",
        ),
        runtime=SimpleNamespace(link_service=links, file_downloader=SimpleNamespace(download=download)),
        persisted=links.links.get(str(target)),
        link_map={},
        force_paths={str(target)} if when == "forced" else None,
        allow_cloud_writes=True,
    )
    assert target.read_bytes() == b"mine"
    assert status.completed_files == 0
    assert not links.calls


@pytest.mark.asyncio
async def test_same_stat_edit_is_not_dropped_at_restart_or_watch(tmp_path):
    path = tmp_path / "note.md"
    path.write_bytes(b"mine")
    os.utime(path, (100, 100))
    link = SyncLinkItem(
        str(path), "doc", "file", "sync", 200, local_hash=digest(b"base"), local_size=4, local_mtime=100
    )
    links = SimpleNamespace(list_by_task=AsyncMock(return_value=[link]))
    runner = SyncTaskRunner(link_service=links)
    task = make_task(tmp_path)
    assert await runner._scan_for_unlinked_files(task) == 1
    assert await runner._filter_unchanged_ready_paths(task, [path]) == [path]
    link.local_hash = digest(b"mine")
    assert await runner._filter_unchanged_ready_paths(task, [path]) == []


def test_install_stops_on_broken_history(tmp_path, monkeypatch):
    from src.services.transfer_guard import (
        LocalChangeError,
        history_dir,
        install_download,
    )

    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "data"))
    target, stage = tmp_path / "a", tmp_path / "b"
    target.write_bytes(b"original")
    stage.write_bytes(b"new")
    before = digest(b"original")
    folder = history_dir("sync", target)
    folder.mkdir(parents=True)
    (folder / before).write_bytes(b"damaged")
    with pytest.raises(LocalChangeError, match="校验"):
        install_download("sync", target, stage, before, baseline=before)
    assert target.read_bytes() == b"original"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"job_status": 0, "token": "doc", "extra": ["1000"]},
        {"job_status": 0, "token": "doc", "extra": ["1005"]},
        {"job_status": 0},
        {"job_status": 2},
        {"job_status": 104},
    ],
)
async def test_incomplete_import_is_not_success(result):
    from src.services.import_task_service import ImportTaskError, ImportTaskService

    service = ImportTaskService(client=object(), base_url="https://example.com")
    service._request_json = AsyncMock(return_value={"data": {"result": result}})
    with pytest.raises(ImportTaskError):
        await service.wait_for_result("test", attempts=1, interval=0)


@pytest.mark.asyncio
async def test_only_import_receipt_determines_identity():
    from src.services.import_task_service import ImportTaskService

    service = ImportTaskService(client=object(), base_url="https://example.com")
    service._request_json = AsyncMock(
        side_effect=[
            {"data": {"result": {"job_status": 2}}},
            {"data": {"result": {"job_status": 0, "token": "correct"}}},
        ]
    )
    assert await service.wait_for_result("test", attempts=2, interval=0) == "correct"


@pytest.mark.asyncio
async def test_mirror_failure_cannot_advance_confirmed_baseline(tmp_path, monkeypatch):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "data"))
    path = tmp_path / "a.md"
    path.write_bytes(b"new")
    links = FakeLinkService()
    link = SyncLinkItem(str(path), "doc", "docx", "sync", 1, local_hash=digest(b"old"))
    links.links[str(path)] = link
    runner = SyncTaskRunner(link_service=links)
    runner._block_service = FakeBlockService()
    runner._rebuild_block_state = AsyncMock()
    runner._resolve_cloud_parent = AsyncMock(return_value="folder")
    runner._fetch_linked_cloud_mtime = AsyncMock(return_value=1)
    runner._sync_markdown_mirror_copy = AsyncMock(side_effect=RuntimeError("mirror"))
    with pytest.raises(RuntimeError, match="mirror"):
        await runner._upload_markdown(
            make_task(tmp_path, sync_mode="upload_only", md_sync_mode="enhanced"),
            SyncTaskStatus("sync"),
            path,
            SimpleNamespace(replace_document_content=AsyncMock()),
            None,
            FakeDriveService([]),
            None,
        )
    assert links.links[str(path)].local_hash == digest(b"old")


@pytest.mark.asyncio
async def test_unknown_creation_is_not_replayed_even_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    path = tmp_path / "file.txt"
    path.write_bytes(b"data")
    links = FakeLinkService()
    sender = SimpleNamespace(publish_snapshot=AsyncMock(side_effect=TimeoutError("uncertain")))
    for exc in (TimeoutError, RuntimeError):
        runner = SyncTaskRunner(link_service=links)
        with pytest.raises(exc):
            await runner._upload_file(make_task(tmp_path), SyncTaskStatus("sync"), path, sender)
    sender.publish_snapshot.assert_awaited_once()
    assert not links.calls


@pytest.mark.asyncio
async def test_dirty_download_registers_conflict_even_if_local_timestamp_is_newer(tmp_path):
    target = tmp_path / "data.md"
    target.write_bytes(b"mine")
    link = SyncLinkItem(
        str(target),
        "cloud",
        "file",
        "sync",
        10,
        local_hash=digest(b"base"),
        local_size=4,
        local_mtime=10,
        cloud_mtime=10,
    )
    conflict = SimpleNamespace(add_conflict=AsyncMock())
    runner = SyncTaskRunner(link_service=FakeLinkService(), conflict_service=conflict)
    status = SyncTaskStatus("sync")
    await runner._download_orchestration_service._download_candidate(
        task=make_task(tmp_path),
        status=status,
        candidate=SimpleNamespace(
            target_dir=tmp_path,
            target_path=target,
            mtime=11,
            node=SimpleNamespace(parent_token="folder"),
            effective_type="file",
            effective_token="cloud",
        ),
        runtime=SimpleNamespace(),
        persisted=link,
        link_map={},
        force_paths=None,
        allow_cloud_writes=True,
    )
    conflict.add_conflict.assert_awaited_once()
    assert target.read_bytes() == b"mine"
    assert status.completed_files == 0 and any(e.status == "conflict" for e in status.last_files)


@pytest.mark.asyncio
async def test_unverified_docx_upload_does_not_proceed_on_refresh(tmp_path):
    path = tmp_path / "local.md"
    path.write_text("edited")
    runner = SyncTaskRunner(link_service=FakeLinkService())
    link = SyncLinkItem(str(path), "gone", "docx", "sync", 1, cloud_parent_token="folder")
    status = SyncTaskStatus("sync")
    blocked = await runner._block_markdown_upload_when_cloud_changed(
        task=make_task(tmp_path),
        status=status,
        path=path,
        link=link,
        file_hash=digest(b"edited"),
        markdown="edited",
        drive_service=FakeDriveService([]),
        force=True,
    )
    assert blocked and status.failed_files == 0
    assert status.protected_files == 1 and status.outcome() == "needs_review"


@pytest.mark.asyncio
async def test_docx_concurrent_change_prevents_delete_and_uses_verified_revision():
    from src.services.docx_revision import write_session
    from src.services.docx_service import DocxService

    response = SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"code": 0, "data": {"document_revision_id": 11}}
    )
    service = DocxService(client=SimpleNamespace(request_with_retry=AsyncMock(return_value=response)))
    service.read_revision = AsyncMock(side_effect=[10, 10, 12])
    with pytest.raises(RuntimeError, match="云文档版本"):
        async with write_session(service, "doc", "doc@1|r=10"):
            await service.delete_children("doc", "root", 1, 2)
            await service.delete_children("doc", "root", 0, 1)
    service._client.request_with_retry.assert_awaited_once()
    assert service._client.request_with_retry.await_args.kwargs["params"]["document_revision_id"] == 10


@pytest.mark.asyncio
async def test_docx_lost_receipt_stops_follow_up_requests():
    from src.services.docx_revision import write_session
    from src.services.docx_service import DocxService

    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"code": 0, "data": {}})
    service = DocxService(client=SimpleNamespace(request_with_retry=AsyncMock(return_value=response)))
    service.read_revision = AsyncMock(return_value=11)
    with pytest.raises(RuntimeError, match="回执"):
        async with write_session(service, "doc", None):
            await service.delete_children("doc", "root", 0, 100)
    service._client.request_with_retry.assert_awaited_once()


@pytest.mark.asyncio
async def test_mirror_is_versioned_by_receipt_not_by_file_name(tmp_path, monkeypatch):
    from src.services.file_uploader import UploadResult
    from test_sync_runner_upload_new_doc import FakeMirrorDriveService

    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    path = tmp_path / "mirror.md"
    path.write_bytes(b"first")
    task = make_task(tmp_path)
    runner = SyncTaskRunner(link_service=FakeLinkService())
    runner._resolve_md_mirror_parent = AsyncMock(return_value="folder")
    runner._list_files_all = AsyncMock(
        side_effect=[
            [],
            [
                SimpleNamespace(type="file", name=path.name, token="other"),
                SimpleNamespace(type="file", name=path.name, token="our"),
            ],
        ]
    )
    uploader = SimpleNamespace(
        publish_snapshot=AsyncMock(
            side_effect=[
                UploadResult("our", digest(b"first")),
                UploadResult("our", digest(b"second"), "2"),
            ]
        )
    )
    for data in [b"first", b"second"]:
        path.write_bytes(data)
        await runner._sync_markdown_mirror_copy(
            task=task,
            status=SyncTaskStatus("sync"),
            path=path,
            file_uploader=uploader,
            drive_service=FakeMirrorDriveService(),
        )
    kwargs = uploader.publish_snapshot.await_args.kwargs
    assert kwargs["existing_token"] == "our" and kwargs["expected_hash"] == digest(b"first")


@pytest.mark.asyncio
async def test_duplicate_asset_names_cannot_overwrite_user_or_each_other(tmp_path):
    import re
    from urllib.parse import unquote

    from src.services.transcoder import DocxTranscoder

    directory = tmp_path / "attachments"
    directory.mkdir()
    path = directory / "a (2).pdf"
    path.write_bytes(b"user")
    blocks = [{"block_id": "root", "block_type": 1, "children": ["first", "second"]}]
    blocks.extend(
        {
            "block_id": token,
            "block_type": 23,
            "parent_id": "root",
            "file": {"token": token, "name": path.name},
        }
        for token in ("first", "second")
    )

    async def download(file_token, target_dir, file_name, mtime):
        (target_dir / file_name).write_bytes(file_token.encode())

    converter = DocxTranscoder(file_downloader=SimpleNamespace(download=download))
    for _ in range(2):
        md = await converter.to_markdown("doc", blocks, base_dir=tmp_path)
        assert path.read_bytes() == b"user"
        links = re.findall(r"\]\(([^)]+)\)", md)
        assert [(tmp_path / unquote(link)).read_bytes() for link in links] == [b"first", b"second"]
    assert len(list(directory.iterdir())) == 3


@pytest.mark.asyncio
async def test_attachment_failed_download_is_not_a_valid_projection(tmp_path):
    from src.services.transcoder import DocxTranscoder

    failure = SimpleNamespace(download=AsyncMock(side_effect=OSError("no data")))
    converter = DocxTranscoder(file_downloader=failure, downloader=failure)
    blocks = [
        {"block_id": "root", "block_type": 1, "children": ["file"]},
        {
            "block_id": "file",
            "block_type": 23,
            "parent_id": "root",
            "file": {"token": "asset", "name": "file.pdf"},
        },
    ]
    with pytest.raises(RuntimeError, match="附件"):
        await converter.to_markdown("doc", blocks, base_dir=tmp_path)


@pytest.mark.asyncio
async def test_upload_only_also_needs_a_verified_cloud_baseline(tmp_path):
    path = tmp_path / "local.md"
    path.write_text("edits")
    runner = SyncTaskRunner(link_service=FakeLinkService())
    link = SyncLinkItem(str(path), "unknown", "docx", "sync", 0, cloud_parent_token="folder")
    status = SyncTaskStatus("sync")
    assert await runner._block_markdown_upload_when_cloud_changed(
        task=make_task(tmp_path, sync_mode="upload_only", md_sync_mode="enhanced"),
        status=status,
        path=path,
        link=link,
        file_hash=digest(b"edits"),
        markdown="edits",
        drive_service=FakeDriveService([]),
    )
    assert status.failed_files == 0 and status.protected_files == 1
    assert status.outcome() == "needs_review"
