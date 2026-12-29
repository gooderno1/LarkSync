"""Execution-level regressions for scope and upload limits. All data is synthetic."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services.drive_service import DriveNode
from src.services.media_uploader import MediaUploader, MediaUploadError
from src.services.sync_download_support_service import DownloadCandidate
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_path_mode import resource_scope
from src.services.sync_runner import SyncTaskStatus
from src.services.sync_scope import ScopePath, SyncScope
from src.services.transfer_guard import fingerprint
from src.services.watcher import FileChangeEvent
from test_sync_path_mode import make_task
from test_sync_path_mode_runtime import delete_service, make_runner


MIB = 1024 * 1024


def limited(root: Path):
    task = make_task(root)
    task.default_max_upload_mib = 1
    task.delete_policy = "strict"
    return task


def large(path: Path) -> Path:
    with path.open("wb") as output:
        output.truncate(MIB + 1)
    return path


def bound(path: Path, *, kind: str = "file", size: int = MIB + 1) -> SyncLinkItem:
    return SyncLinkItem(
        local_path=str(path), cloud_token=path.name, cloud_type=kind,
        task_id="rules-task", updated_at=1, local_size=size, local_hash="old",
    )


def candidate(path: Path) -> DownloadCandidate:
    return DownloadCandidate(
        node=DriveNode(token=path.name, name=path.name, type="file"), relative_dir=Path("."),
        effective_token=path.name, effective_type="file", target_dir=path.parent, target_path=path, mtime=1,
    )


@pytest.mark.asyncio
async def test_forced_and_batch_upload_report_large_files_without_dispatch(tmp_path: Path) -> None:
    runner = make_runner()
    task = limited(tmp_path)
    big = large(tmp_path / "big.pdf")
    status = SyncTaskStatus(task_id=task.id)
    runner._upload_file = AsyncMock()
    await runner._upload_path(task, status, big, None, None, None, None, force=True)
    runner._upload_file.assert_not_awaited()
    assert status.skipped_files == 1
    assert "1 MiB" in status.last_files[-1].message
    with pytest.raises(ValueError, match="1 MiB"):
        await runner.run_conflict_upload(task, big)
    status = SyncTaskStatus(task_id=task.id)
    runner._resolve_upload_runtime_services = lambda: SimpleNamespace(owned_services=[])
    await runner._run_upload(task, status, allow_deletes=False)
    runner._upload_file.assert_not_awaited()
    assert status.skipped_files == status.total_files == 1
    assert any(event.path == str(big) and "1 MiB" in event.message for event in status.last_files)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["draft.md", "report.pdf"])
async def test_snapshot_rechecks_limit_against_actual_bytes(tmp_path: Path, monkeypatch, name: str) -> None:
    from src.services import sync_runner
    from contextlib import contextmanager

    runner = make_runner()
    task = limited(tmp_path)
    path = tmp_path / name
    path.write_bytes(b"ok")
    snapshot = large(tmp_path / "frozen")
    status = SyncTaskStatus(task_id=task.id)

    @contextmanager
    def changed(_path):
        yield snapshot

    monkeypatch.setattr(sync_runner, "upload_snapshot", changed)
    runner._path_upload_service.upload_file = AsyncMock()
    runner._markdown_upload_service.upload_markdown = AsyncMock()
    await runner._upload_path(task, status, path, None, None, None, None)
    runner._path_upload_service.upload_file.assert_not_awaited()
    runner._markdown_upload_service.upload_markdown.assert_not_awaited()
    assert status.skipped_files == 1
    assert "1 MiB" in status.last_files[-1].message


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unmapped", "modified", "unchanged", "absent"])
async def test_download_preserves_oversized_edits_but_does_not_cap_downloads(tmp_path: Path, state: str) -> None:
    runner = make_runner()
    task = limited(tmp_path)
    path = tmp_path / "manual.pdf"
    if state != "absent":
        large(path)
    link = bound(path) if state in {"modified", "unchanged"} else None
    if state == "unchanged":
        link.local_hash = fingerprint(path)
    status = SyncTaskStatus(task_id=task.id, trigger_source="conflict_resolution")
    service = runner._download_orchestration_service
    service._download_file_candidate = AsyncMock()
    await service._download_candidate(
        task=task, status=status, candidate=candidate(path), runtime=SimpleNamespace(),
        persisted=link, link_map={}, force_paths={str(path)}, allow_cloud_writes=False,
    )
    if state in {"modified", "unmapped"}:
        service._download_file_candidate.assert_not_awaited()
        assert status.skipped_files == 1 and status.failed_files == 0
        assert "1 MiB" in status.last_files[-1].message
    else:
        service._download_file_candidate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["local", "cloud"])
async def test_missing_oversized_binding_and_pending_deletion_are_protected(tmp_path: Path, source: str) -> None:
    task = limited(tmp_path)
    path = tmp_path / "large.pdf"
    link = bound(path)
    pending = SimpleNamespace(
        id="old", local_path=str(path), cloud_type="file", cloud_token=link.cloud_token, source=source,
    )
    service, tombstones = delete_service([link], [pending])
    params = dict(task=task, status=SyncTaskStatus(task_id=task.id), record_event=lambda *a: None)
    await service.enqueue_local_delete_tombstone(**params, local_path=path, reason="gone")
    await service.enqueue_missing_local_deletes(**params)
    await service.enqueue_cloud_missing_deletes(**params, persisted_links=[link], cloud_paths=set())
    tombstones.create_or_refresh.assert_not_awaited()
    drive = SimpleNamespace(delete_file=AsyncMock())
    service.cleanup_deleted_state = AsyncMock()
    await service.process_pending_deletes(
        **params, drive_service=drive, silence_path=lambda *a, **kw: None, known_cloud_tokens=set(),
    )
    drive.delete_file.assert_not_awaited()
    service.cleanup_deleted_state.assert_not_awaited()
    assert tombstones.mark_status.await_args.kwargs["status"] == "cancelled"


@pytest.mark.asyncio
async def test_oversized_missing_child_protects_folder_tombstone(tmp_path: Path) -> None:
    task = limited(tmp_path)
    directory = tmp_path / "old"
    folder = bound(directory, kind="folder", size=0)
    child = bound(directory / "big.pdf")
    pending = SimpleNamespace(
        id="old", local_path=str(directory), cloud_type="folder", cloud_token=folder.cloud_token, source="local",
    )
    service, tombstones = delete_service([folder, child], [pending])
    drive = SimpleNamespace(delete_file=AsyncMock())
    service._confirm_folder_members = AsyncMock()
    await service.process_pending_deletes(
        task=task, status=SyncTaskStatus(task_id=task.id), record_event=lambda *a: None,
        drive_service=drive, silence_path=lambda *a, **kw: None,
    )
    service._confirm_folder_members.assert_not_awaited()
    drive.delete_file.assert_not_awaited()
    assert tombstones.mark_status.await_args.kwargs["status"] == "cancelled"


@pytest.mark.asyncio
async def test_media_rechecks_actual_bytes_before_upload(tmp_path: Path, monkeypatch) -> None:
    task = limited(tmp_path)
    image = tmp_path / "chart.png"
    image.write_bytes(b"tiny")
    uploader = MediaUploader(client=SimpleNamespace())
    uploader._request_json = AsyncMock(return_value={"data": {"file_token": "uploaded"}})
    monkeypatch.setattr(Path, "read_bytes", lambda self: b"x" * (MIB + 1))
    with resource_scope(task), pytest.raises(MediaUploadError, match="(限制|上限|规则)"):
        await uploader.upload_image(image, "doc")
    uploader._request_json.assert_not_awaited()


def selection(root: Path):
    task = limited(root)
    task.sync_scope = SyncScope(
        mode="selected", root="project",
        included=(ScopePath(path="project/current/final.md", kind="file"),),
    )
    return task


@pytest.mark.asyncio
async def test_partial_scope_walk_and_move_only_admit_selected_paths(tmp_path: Path) -> None:
    task = selection(tmp_path)
    inside = tmp_path / "project/current/final.md"
    draft = tmp_path / "project/current/draft.md"
    old = tmp_path / "project/history/old.md"
    other = tmp_path / "other.md"
    for path in (inside, draft, old, other):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"example")
    runner = make_runner()
    assert not runner._should_ignore_path(task, inside.parent)
    assert runner._should_ignore_path(task, old.parent)
    assert set(runner._iter_local_files(task)) == {inside, other}
    runner.queue_local_change(task.id, tmp_path / "previous/old.md")
    await runner._handle_local_event(task, FileChangeEvent(
        event_type="moved", src_path=str(tmp_path / "previous"), dest_path=str(tmp_path / "project"),
        is_directory=True, timestamp=2,
    ))
    assert set(runner._pending_uploads[task.id]) == {str(inside)}
    with pytest.raises(ValueError):
        await runner.run_conflict_download(task, old, "old")
    for path in (inside, draft):
        await runner._handle_local_event(task, FileChangeEvent(
            event_type="moved", src_path=str(path), dest_path=str(old),
            is_directory=False, timestamp=3,
        ))
    assert not runner._pending_uploads[task.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "docx", None])
async def test_restricted_dependency_prevents_publication_and_mirror(tmp_path: Path, kind) -> None:
    task = selection(tmp_path)
    path = tmp_path / "project/current/final.md"
    path.parent.mkdir(parents=True)
    path.write_text("[old](draft.pdf#page=2)", encoding="utf-8")
    (path.parent / "draft.pdf").write_bytes(b"draft")
    runner = make_runner()
    service = runner._markdown_upload_service
    service._link_service = SimpleNamespace(get_by_local_path=AsyncMock(
        return_value=bound(path, kind=kind, size=20) if kind else None,
    ))
    service._upload_file = AsyncMock()
    service._sync_markdown_mirror_copy = AsyncMock()
    service._create_cloud_doc_for_markdown = AsyncMock()
    status = SyncTaskStatus(task_id=task.id)
    runtime = SimpleNamespace(
        docx_service=None, file_uploader=None, drive_service=None, import_task_service=None, owned_services=[],
    )
    await runner._upload_orchestration_service.run_upload_paths(
        task=task, status=status, runtime=runtime, paths=[path], force_paths={str(path)}, allow_deletes=False,
    )
    assert status.skipped_files == 1
    assert "引用" in status.last_files[-1].message
    service._upload_file.assert_not_awaited()
    service._sync_markdown_mirror_copy.assert_not_awaited()
    service._create_cloud_doc_for_markdown.assert_not_awaited()


def test_reference_preflight_deduplicates_and_ignores_external_and_code(tmp_path: Path) -> None:
    from src.services.sync_markdown_upload_service import restricted_references

    task = selection(tmp_path)
    path = tmp_path / "project/current/final.md"
    path.parent.mkdir(parents=True)
    graphic = large(tmp_path / "report.png")
    old = path.parent / "old file.pdf"
    text = (
        "[a](old%20file.pdf#page=1) [b](old%20file.pdf#page=2)\n"
        "![image](../../report.png) [remote](https://example.invalid/file.pdf)\n"
        "`[do not read](code.md)` [local](#part)\n"
        "![[old file.pdf#page=3]]\n"
    )
    assert restricted_references(task, path, text) == [old, graphic]
    task.sync_scope = SyncScope(size_exempt=(ScopePath(path="report.png", kind="file"),))
    assert restricted_references(task, path, text) == []


def test_dependencies_distinguish_user_exclusions_from_folders_and_assets(tmp_path: Path) -> None:
    from src.services.sync_markdown_upload_service import restricted_references

    task = limited(tmp_path)
    task.ignored_subpaths = ["drafts"]
    (tmp_path / "drafts").mkdir()
    text = "[dir](drafts) ![img](assets/chart.png) [x](drafts/source.pdf#page=1)"
    assert restricted_references(task, tmp_path / "note.md", text) == [tmp_path / "drafts/source.pdf"]


@pytest.mark.asyncio
async def test_partial_cloud_scan_does_not_mistake_moved_object_for_deletion(tmp_path: Path) -> None:
    task = selection(tmp_path)
    runner = make_runner()
    service = runner._download_orchestration_service
    old = tmp_path / "source.pdf"
    old.write_bytes(b"local")
    row = bound(old, size=5)
    row.local_hash = fingerprint(old)
    links = SimpleNamespace(list_by_task=AsyncMock(return_value=[row]), upsert_link=AsyncMock())
    pending = SimpleNamespace(create_or_refresh=AsyncMock(), list_pending=AsyncMock(return_value=[]))
    runner._delete_sync_service._tombstone_service = pending
    service._download_candidate = AsyncMock()

    async def scan(*a, skip_folder, on_file, **kw):
        if not skip_folder(("project", "old")):
            on_file(DriveNode(token=row.cloud_token, name="source.pdf", type="file"), ("project", "old"))
        return DriveNode(token="root", name="root", type="folder")

    runtime = SimpleNamespace(
        drive_service=SimpleNamespace(scan_folder=scan), link_service=links,
        sheet_service=None, bitable_service=None, owned_services=[],
    )
    await service.run_download(task=task, status=SyncTaskStatus(task_id=task.id), runtime=runtime)
    pending.create_or_refresh.assert_not_awaited()
    service._download_candidate.assert_not_awaited()
    links.upsert_link.assert_not_awaited()
    assert old.read_bytes() == b"local"


@pytest.mark.asyncio
async def test_historical_alias_cannot_trigger_review_for_excluded_original(tmp_path: Path, monkeypatch) -> None:
    from src.services import sync_runner

    task = selection(tmp_path)
    runner = make_runner()
    source = tmp_path / "project/current/final.md"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"notes")
    row = bound(source, kind="docx", size=5)
    row.review_pending, row.cloud_name = True, "old"
    runner._link_service = SimpleNamespace(pending_reviews=AsyncMock(return_value=[row]))
    runner._initial_upload_scanned.add(task.id)
    runner._has_pending_tombstones = AsyncMock(return_value=False)
    runner._review_upload_batch = AsyncMock()
    await runner._run_scheduled_upload_observed(task, sync_runner.SyncRuntime())
    runner._review_upload_batch.assert_not_awaited()
