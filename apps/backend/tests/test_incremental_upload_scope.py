from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services.drive_service import DriveFile, DriveFileList, DriveService
from src.services.review_flow import already_reviewed, review_run
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_path_mode import PathSyncRule
from src.services.sync_runner import SyncTaskStatus
from src.services.sync_upload_orchestration_service import UploadRuntimeServices
from test_native_safety import make_task
from test_sync_runner_upload_new_doc import FakeLinkService
from test_upload_limits import runner_for

pytestmark = pytest.mark.asyncio


def folder(name, token, parent=None):
    return DriveFile(name=name, token=token, type="folder", parent_token=parent)


async def test_incremental_mixed_task_lists_only_affected_branches_and_all_pages(tmp_path):
    task = make_task(tmp_path, path_sync_rules=[PathSyncRule(kind="folder", path="inbox", sync_mode="upload_only")])
    root_files = [folder(f"unrelated{i}", f"unused{i}") for i in range(200)]
    path = tmp_path / "inbox" / "data" / "p.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic")
    pages = {
        ("folder", None): DriveFileList(files=root_files, has_more=True, next_page_token="last"),
        ("folder", "last"): DriveFileList(files=[folder("inbox", "a")]),
        ("a", None): DriveFileList(files=[folder("data", "b"), folder("archive", "else")]),
        ("b", None): DriveFileList(files=[]),
    }
    runner = runner_for(FakeLinkService())
    runner._has_pending_tombstones = AsyncMock(return_value=False)
    runner._upload_path = AsyncMock()
    drive = DriveService(client=object())
    drive.list_files = AsyncMock(side_effect=lambda token, page_token=None: pages[token, page_token])
    with review_run(scheduled=True):
        await runner._upload_orchestration_service.run_upload_paths(
            task=task, status=SyncTaskStatus("sync", trigger_source="scheduled_upload"),
            paths=iter([path]), runtime=UploadRuntimeServices(None, None, drive, None, []),
            claim=lambda _: True, allow_deletes=False,
        )
    assert drive.list_files.await_count <= 4
    assert runner._upload_path.await_count == 1


@pytest.mark.parametrize("name", ["inbox", "Inbox"])
async def test_target_branch_preserves_ambiguous_folder_guard(tmp_path, name):
    task = make_task(tmp_path, sync_mode="upload_only")
    path = tmp_path / "inbox" / "new.bin"
    runner = runner_for(FakeLinkService())
    runner._has_pending_tombstones = AsyncMock(return_value=False)
    drive = DriveService(client=object())
    drive.list_files = AsyncMock(side_effect=lambda token, **kw: DriveFileList(
        files=[folder("inbox", "a"), folder(name, "b")] if token == "folder" else [],
    ))
    with review_run(scheduled=True):
        await runner._prefill_links_from_cloud(task, drive, targets=[path])
        if name == "inbox":
            assert already_reviewed(path)
    with pytest.raises(RuntimeError):
        await runner._resolve_cloud_parent(task, path, drive)


@pytest.mark.parametrize("fault", ["new_id", "missing", "duplicate_token", "wrong_parent", "shortcut", "unverified_alias"])
async def test_folder_cache_cannot_rebind_a_moved_or_ambiguous_parent(tmp_path, fault):
    task = make_task(tmp_path)
    path = tmp_path / "inbox" / "item.pdf"
    links = FakeLinkService()
    links.links[str(path.parent)] = SyncLinkItem(str(path.parent), "known", "folder", task.id, 1, "folder")
    runner = runner_for(links)
    runner._cloud_folder_cache = {(task.id, "inbox"): "known"}
    items = {
        "new_id": [folder("inbox", "new")],
        "missing": [],
        "duplicate_token": [folder("inbox", "known"), folder("elsewhere", "known")],
        "wrong_parent": [folder("inbox", "known", "elsewhere")],
        "shortcut": [DriveFile(type="shortcut", name="inbox", token="shortcut")],
        "unverified_alias": [folder("inbox", "known"), folder("inbox.", "other")],
    }
    drive = SimpleNamespace(list_files=AsyncMock(return_value=DriveFileList(files=items[fault])), create_folder=AsyncMock())
    with pytest.raises(RuntimeError):
        await runner._resolve_cloud_parent(task, path, drive)
    assert links.links[str(path.parent)].cloud_token == "known"
    drive.create_folder.assert_not_awaited()


async def test_mirror_folder_named_root_is_a_child_and_never_trusts_old_location(tmp_path):
    from src.services.download_manifest import MIRROR_FOLDER_NAME

    task = make_task(tmp_path)
    runner = runner_for(FakeLinkService())
    root = folder(MIRROR_FOLDER_NAME, "mirrors", "folder")
    pages = {"folder": [root], "mirrors": [folder("root", "nested", "mirrors")]}
    drive = SimpleNamespace(
        list_files=AsyncMock(side_effect=lambda token, **kw: DriveFileList(files=pages[token])),
        create_folder=AsyncMock(),
    )
    args = dict(task=task, path=tmp_path / "root" / "note.md", drive_service=drive)
    assert await runner._resolve_md_mirror_parent(**args) == "nested"
    pages["folder"].append(folder(MIRROR_FOLDER_NAME, "second", "folder"))
    with pytest.raises(RuntimeError):
        await runner._resolve_md_mirror_parent(**args)
    drive.create_folder.assert_not_awaited()


async def test_mirror_outside_task_is_not_redirected_into_root(tmp_path):
    runner = runner_for(FakeLinkService())
    task = make_task(tmp_path)
    drive = SimpleNamespace(list_files=AsyncMock(), create_folder=AsyncMock())
    for path in (tmp_path.parent / "outside.md", tmp_path / ".." / "note.md"):
        with pytest.raises(RuntimeError):
            await runner._resolve_md_mirror_parent(task=task, path=path, drive_service=drive)
    drive.list_files.assert_not_awaited()
    drive.create_folder.assert_not_awaited()
