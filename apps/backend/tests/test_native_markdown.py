"""The object type, never Markdown syntax, determines transfer semantics."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_native_safety import digest, make_task
from test_sync_runner_upload_new_doc import FakeLinkService, FakeMirrorDriveService

from src.api.sync_task_models import SyncTaskCreateRequest
from src.services.file_uploader import UploadResult
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_runner import SyncTaskRunner
from src.services.sync_runner_state import SyncTaskStatus


def test_native_md_is_default_for_new_request_and_model(tmp_path):
    payload = SyncTaskCreateRequest(local_path=str(tmp_path), cloud_folder_token="folder")
    assert payload.md_sync_mode == make_task(tmp_path).md_sync_mode == "native"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["native", "enhanced", "doc_only"])
@pytest.mark.parametrize(
    "original",
    [
        b"\xef\xbb\xbf---\r\ntags: [abc]\r\n---\r\n[ref](../a%20b/document.pdf#page=9)\r\n\r\n",
        b"\xff\xfeA\x00B\x00\n\x00",
        b"| A | B |\n|---|---|\n" + b"| [a](book.pdf#page=12) | ![x](../a.png) |\n" * 120,
    ],
)
async def test_new_local_md_is_always_binary_round_trip(tmp_path, mode, original, monkeypatch):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    work = tmp_path / "work"
    work.mkdir()
    path = work / "My note.MD"
    path.write_bytes(original)
    links = FakeLinkService()
    drive = FakeMirrorDriveService()
    stored = []
    task = make_task(work, md_sync_mode=mode)
    runner = SyncTaskRunner(link_service=links)
    runner._resolve_cloud_parent = AsyncMock(return_value="folder")
    runner._sync_markdown_mirror_copy = AsyncMock()
    runner._create_cloud_doc_for_markdown = AsyncMock(side_effect=AssertionError("unexpected conversion"))

    async def publish(snapshot, parent, **kwargs):
        assert snapshot.name == path.name and parent == "folder"
        assert kwargs["existing_token"] == (None if not stored else "raw")
        stored.append(snapshot.read_bytes())
        from src.services.drive_service import DriveFile, DriveFileList

        drive.list_files = AsyncMock(
            return_value=DriveFileList(files=[DriveFile(name=path.name, type="file", token="raw")])
        )
        return UploadResult("raw", digest(stored[-1]), str(len(stored)))

    upload = SimpleNamespace(publish_snapshot=publish)
    for data in (original, original + b"\r\n"):
        path.write_bytes(data)
        status = SyncTaskStatus("sync")
        await runner._upload_path(task, status, path, None, upload, drive, None)
        link = links.links[str(path)]
        assert status.completed_files == 1 and not status.failed_files
        assert stored[-1] == data and link.local_hash == digest(data) and link.cloud_type == "file"

    path.unlink()

    async def download(**kwargs):
        assert kwargs["file_token"] == "raw"
        (kwargs["target_dir"] / kwargs["file_name"]).write_bytes(stored[-1])

    status = SyncTaskStatus("sync")
    await runner._download_orchestration_service._download_candidate(
        task=task,
        status=status,
        candidate=SimpleNamespace(
            target_dir=work,
            target_path=path,
            mtime=1000,
            node=SimpleNamespace(parent_token="folder", name=path.name),
            effective_type="file",
            effective_token="raw",
        ),
        runtime=SimpleNamespace(link_service=links, file_downloader=SimpleNamespace(download=download)),
        persisted=link,
        link_map={},
        force_paths=None,
        allow_cloud_writes=True,
    )
    assert status.completed_files == 1 and path.read_bytes() == original + b"\r\n"
    assert len(stored) == 2
    runner._sync_markdown_mirror_copy.assert_not_awaited()
    runner._create_cloud_doc_for_markdown.assert_not_awaited()
    assert not drive.created_folders and not drive.deleted


@pytest.mark.asyncio
@pytest.mark.parametrize("raced", [False, True])
async def test_native_mode_keeps_verified_docx_binding(tmp_path, monkeypatch, raced):
    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    path = tmp_path / "note.md"
    path.write_bytes(b"new")
    task = make_task(tmp_path, md_sync_mode="native")
    links = FakeLinkService()
    links.links[str(path)] = SyncLinkItem(
        str(path),
        "doc",
        "docx",
        "sync",
        10,
        local_hash=digest(b"old"),
        cloud_parent_token="folder",
        cloud_revision="doc@10|r=2",
    )
    runner = SyncTaskRunner(link_service=links)
    runner._block_service = SimpleNamespace(list_blocks=AsyncMock(return_value=[]))
    runner._rebuild_block_state = AsyncMock()
    runner._fetch_linked_cloud_mtime = AsyncMock(return_value=10)
    runner._resolve_cloud_parent = AsyncMock(return_value="folder")
    from src.services.docx_revision import active_write

    async def replace(*args, **kwargs):
        active_write().advance({"data": {"document_revision_id": 3}})

    doc = SimpleNamespace(
        read_revision=AsyncMock(side_effect=[2, 3] if raced else [2, 2, 3]),
        replace_document_content=AsyncMock(side_effect=replace),
    )
    uploader = SimpleNamespace(publish_snapshot=AsyncMock())
    status = SyncTaskStatus("sync")
    if raced:
        with pytest.raises(RuntimeError, match="云文档版本不同"):
            await runner._upload_path(task, status, path, doc, uploader, FakeMirrorDriveService(), None)
        doc.replace_document_content.assert_not_awaited()
        assert links.links[str(path)].cloud_revision.endswith("|r=2")
        return
    await runner._upload_path(task, status, path, doc, uploader, FakeMirrorDriveService(), None)
    assert doc.read_revision.await_count == 3
    doc.replace_document_content.assert_awaited_once_with(
        "doc", "new", base_path=tmp_path.as_posix(), update_mode="full"
    )
    assert status.completed_files == 1 and links.links[str(path)].cloud_type == "docx"
    assert links.links[str(path)].cloud_revision.endswith("|r=3")
    uploader.publish_snapshot.assert_not_awaited()


@pytest.mark.parametrize("direction", ["upload_only", "bidirectional"])
def test_md_download_only_prevents_indirect_remote_delete(tmp_path, direction):
    from src.services.sync_path_mode import can_delete_path, path_supports_direction

    task = make_task(tmp_path, sync_mode=direction, md_sync_mode="download_only")
    directory = tmp_path / "mixed"
    target = directory / "guard.MD"
    assert not path_supports_direction(task, target, "upload")
    assert not can_delete_path(task, target, "upload")
    assert not can_delete_path(task, directory, "upload", is_directory=True)
    assert can_delete_path(task, directory / "other.txt", "upload")
    if direction == "bidirectional":
        assert path_supports_direction(task, target, "download")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "docx", "folder"])
async def test_md_download_only_cancels_existing_delete_and_skips_new_marker(tmp_path, kind):
    from test_sync_path_mode_runtime import delete_service

    task = make_task(tmp_path, md_sync_mode="download_only", delete_policy="strict")
    path = tmp_path / ("mixed" if kind == "folder" else "note.md")
    link = SyncLinkItem(str(path), "cloud", kind, task.id, 1, local_hash="confirmed")
    item = SimpleNamespace(
        id="old", local_path=str(path), cloud_type=kind, cloud_token="cloud", source="local"
    )
    service, markers = delete_service([link], [item])
    status = SyncTaskStatus(task.id)
    drive = SimpleNamespace(delete_file=AsyncMock())
    await service.enqueue_local_delete_tombstone(
        task=task,
        status=status,
        local_path=path,
        reason="moved",
        record_event=lambda *args: None,
    )
    await service.enqueue_missing_local_deletes(task=task, status=status, record_event=lambda *args: None)
    markers.create_or_refresh.assert_not_awaited()
    await service.process_pending_deletes(
        task=task,
        status=status,
        drive_service=drive,
        record_event=lambda *args: None,
        silence_path=lambda *args: None,
    )
    drive.delete_file.assert_not_awaited()
    assert markers.mark_status.await_args.kwargs["status"] == "cancelled"
