from contextlib import asynccontextmanager

import httpx
import pytest

from src.services.drive_service import DriveFile, DriveFileList, DriveService
from src.services.file_downloader import FileDownloader


@pytest.mark.asyncio
async def test_streaming_download_is_atomic_and_keeps_cloud_mtime(tmp_path):
    class Client:
        fail = True

        @asynccontextmanager
        async def stream(self, method, url):
            async def chunks():
                yield b"a" * 200000
                assert (tmp_path / "data.bin").read_bytes() == b"previous"
                if self.fail:
                    raise OSError("network interrupted")
                yield b"end"
            yield httpx.Response(200, content=chunks())

    target = tmp_path / "data.bin"
    target.write_bytes(b"previous")
    client = Client()
    worker = FileDownloader(client=client)
    with pytest.raises(OSError):
        await worker.download("x", "data.bin", tmp_path, 1700000000)
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"previous"
    client.fail = False
    await worker.download("x", "data.bin", tmp_path, 1700000000)
    assert target.read_bytes() == b"a" * 200000 + b"end"
    assert target.stat().st_mtime == 1700000000


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["repeated", None])
async def test_incomplete_pages_cannot_be_used_as_complete_inventory(cursor):
    class Drive(DriveService):
        async def list_files(self, *args, **kwargs):
            return DriveFileList(files=[], has_more=True, next_page_token=cursor)

    with pytest.raises(RuntimeError, match="分页"):
        await Drive(client=object()).scan_folder("root", on_file=lambda *_: None)


@pytest.mark.asyncio
async def test_scan_retains_folder_structure_but_releases_each_file():
    class Drive(DriveService):
        async def list_files(self, folder_token, page_token=None):
            def file(k, kind="file"):
                return DriveFile(token=k, type=kind, name=k)
            if folder_token == "sub":
                return DriveFileList(files=[file("nested")])
            if not page_token:
                return DriveFileList(files=[file("first"), file("sub", "folder")],
                                     has_more=True, next_page_token="p2")
            return DriveFileList(files=[file("last")])

    seen = []
    tree = await Drive(client=object()).scan_folder(
        "root", on_file=lambda node, parts: seen.append((node.token, parts)),
    )
    assert seen == [("first", ()), ("nested", ("sub",)), ("last", ())]
    assert len(tree.children) == 1
    assert tree.children[0].children == []



@pytest.mark.asyncio
async def test_cross_page_decision_keeps_previous_token_and_complete_delete_guard(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from src.services.drive_service import DriveNode
    from src.services.sync_link_service import SyncLinkItem
    from src.services.sync_runner import SyncTaskRunner, SyncTaskStatus
    from test_sync_path_mode import make_task

    class Drive:
        async def scan_folder(self, *args, on_file, **kwargs):
            for i in range(301):
                on_file(DriveNode(name="same.txt" if i in {0, 300} else f"{i}.txt",
                                  token=str(i), type="file", modified_time=str(900-i)), ())
            on_file(DriveNode(name="hidden.txt", token="mirror", type="file"),
                    ("_LarkSync_MD_Mirror",))
            return DriveNode(name="root", type="folder", token="root")

    task = make_task(tmp_path)
    service = SyncTaskRunner()._download_orchestration_service
    service._record_event = Mock()
    service._download_candidate = AsyncMock()
    service._enqueue_cloud_missing_deletes = AsyncMock()
    service._process_pending_deletes = AsyncMock()
    link = SyncLinkItem(str(tmp_path / "same.txt"), "300", "file", task.id, 1.0)
    runtime = SimpleNamespace(drive_service=Drive(), owned_services=[], sheet_service=None,
                              bitable_service=None, link_service=SimpleNamespace(
                                  list_by_task=AsyncMock(return_value=[link])))
    status = SyncTaskStatus(task_id=task.id)
    await service.run_download(task=task, status=status, runtime=runtime)
    calls = service._download_candidate.await_args_list
    assert [call.kwargs["candidate"].effective_token for call in calls] == [
        "300", *(str(i) for i in range(1, 300))]
    assert status.skipped_files == 1 and status.total_files == 301
    assert calls[0].kwargs["persisted"] == link
    assert len(calls[0].kwargs["link_map"]) == 301
    guard = service._enqueue_cloud_missing_deletes.await_args.kwargs
    assert {str(i) for i in range(301)} <= guard["known_cloud_tokens"]
    assert "mirror" not in guard["known_cloud_tokens"]
    assert str(tmp_path / "same.txt") in guard["cloud_paths"]



@pytest.mark.asyncio
async def test_last_page_error_never_reaches_delete_or_file_write(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.services.sync_runner import SyncTaskRunner, SyncTaskStatus
    from test_sync_path_mode import make_task

    class Drive(DriveService):
        async def list_files(self, folder_token, page_token=None):
            if page_token:
                raise ConnectionError("simulation")
            return DriveFileList(files=[DriveFile(name="one", type="file", token="a")],
                                 has_more=True, next_page_token="next")

    task = make_task(tmp_path)
    service = SyncTaskRunner()._download_orchestration_service
    for name in ("_enqueue_cloud_missing_deletes", "_process_pending_deletes",
                 "_download_candidate", "_sync_cloud_folder_links"):
        setattr(service, name, AsyncMock())
    runtime = SimpleNamespace(drive_service=Drive(client=object()), owned_services=[])
    with pytest.raises(ConnectionError):
        await service.run_download(task=task, status=SyncTaskStatus(task_id=task.id), runtime=runtime)
    service._enqueue_cloud_missing_deletes.assert_not_awaited()
    service._process_pending_deletes.assert_not_awaited()
    service._download_candidate.assert_not_awaited()
    service._sync_cloud_folder_links.assert_not_awaited()
