"""Proof-based upgrade automation on a disposable workspace."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from src.services.review_flow import review_binding
from src.services.transfer_guard import fingerprint
from test_legacy_file_bindings import Docs, isolated_links, node, task  # noqa: F401
from test_legacy_review_regressions import complete_drive
from test_sync_runner import FakeTranscoder
from test_upgrade_review_flow import new_runner, pending_file, upload_task

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "local,ok",
    [
        (b"\xef\xbb\xbf# id\nline", True),
        (b"# id\r\nline", True),
        (b"# id\nline", True),
        (b"# id\r\nline\n", True),
        (b"# id\nline\n\n", False),
        (b"# id\t\nline", False),
        (b"# id  \nline", False),
        (b"# id\nline ", False),
        (b"# id\rline", False),
        (b"# id\nline\x00", False),
        (b"\xff# id\nline", False),
        (b"# id\nline#page=5", False),
        (b"# id\nLine", False),
        (b"# id\n\xef\xbb\xbfline", False),
    ],
)
async def test_only_md_transport_differences_accepted_with_original_byte_baseline(
    tmp_path, links, local, ok
):
    root = tmp_path / "w"
    path = await pending_file(links, root, local)
    mtime = path.stat().st_mtime_ns
    renderer = FakeTranscoder()
    renderer.to_markdown = AsyncMock(return_value="# id\nline")
    drive = complete_drive([node("id", "A", "docx")])
    runner = new_runner(links, drive, projector=renderer)
    await runner.run_task(upload_task(root))
    status = runner.get_status("task")
    row = await links.get_by_local_path(str(path))
    assert status.failed_files == 0 and status.review_files == int(not ok)
    assert row.review_pending != ok
    assert path.read_bytes() == local and path.stat().st_mtime_ns == mtime
    if ok:
        assert row.local_hash == hashlib.sha256(local).hexdigest()
        assert row.local_size == len(local) and row.local_mtime == path.stat().st_mtime
        assert row.cloud_revision.endswith("|r=11") and row.resource_sync_revision == row.cloud_revision
        await runner.run_task(upload_task(root))
        assert runner.get_status("task").failed_files == 0
        assert renderer.to_markdown.await_count == 1
        runner._sync_markdown_mirror_copy.assert_not_awaited()
    else:
        assert row.local_hash == "a" * 64 and row.cloud_revision == "old"


async def test_normalized_match_still_requires_live_resource_bytes(tmp_path, links):
    root = tmp_path / "work"
    path = await pending_file(links, root, b"\xef\xbb\xbf[one](image.png)\n")
    (root / "image.png").write_bytes(b"new")

    class Renderer(FakeTranscoder):
        async def to_markdown(self, *args, base_dir=None, **kwargs):
            (base_dir / "image.png").write_bytes(b"old")
            return "[one](image.png)"

    drive = complete_drive([node("id", "A", "docx")])
    item = await links.get_by_local_path(str(path))
    result = await review_binding(upload_task(root), item, links, drive, Docs(), Renderer())
    assert result.status == "review_required"
    assert (await links.get_by_local_path(str(path))).review_pending
    assert (root / "image.png").read_bytes() == b"new"


async def test_unrelated_bindings_are_not_copied_or_sorted_per_document(tmp_path, links):
    from src.services.transcoder import DocxTranscoder

    root = tmp_path / "w"
    path = await pending_file(links, root, b"hello")

    class LargeMap(dict):
        def keys(self):
            raise AssertionError("a document without URLs must not collect all keys")

        def items(self):
            raise AssertionError("must not rebase the entire task")

        def __iter__(self):
            raise AssertionError("must not enumerate unrelated files")

    other = LargeMap({str(i): root / str(i) for i in range(30000)})
    docs = Docs()
    docs.list_blocks = AsyncMock(
        return_value=[
            dict(block_type=1, block_id="id", children=["text"]),
            dict(
                block_type=2,
                block_id="text",
                parent_id="id",
                text={"elements": [{"text_run": {"content": "hello"}}]},
            ),
        ]
    )
    drive = complete_drive([node("id", "A", "docx")])
    item = await links.get_by_local_path(str(path))
    renderer = DocxTranscoder()
    try:
        result = await review_binding(
            upload_task(root), item, links, drive, docs, renderer, references=other
        )
        assert result.status == "reviewed"
    finally:
        await renderer.close()


async def test_upgrade_indexes_are_available_on_the_migrated_database(links):
    async with links._session_maker() as session:
        names = {row[1] for row in await session.execute(text("PRAGMA index_list(sync_links)"))}
        assert {"idx_review_queue", "idx_sync_object_bindings"} <= names


async def batch_files(links, root, bodies, *, same_stat=True):
    root.mkdir(exist_ok=True)
    files = []
    for key, body in bodies.items():
        path = root / (key + ".md")
        path.write_bytes(body)
        file_time = path.stat().st_mtime
        await links.upsert_link(
            str(path),
            key,
            "docx",
            "task",
            review_pending=True,
            cloud_parent_token="root",
            cloud_mtime=2,
            local_hash=fingerprint(path) if same_stat else "0" * 64,
            local_mtime=file_time,
            local_size=len(body),
            cloud_revision="untrusted",
        )
        files.append(node(key, key, "docx"))
    return files


@pytest.mark.parametrize("mode", ["upload_only", "download_only", "bidirectional"])
async def test_due_even_without_watcher_bounded_and_resumes_after_restart(
    tmp_path, links, monkeypatch, mode
):
    from src.services import review_flow

    monkeypatch.setattr(review_flow, "REVIEW_BATCH_SIZE", 2, raising=False)
    root = tmp_path / "batch"
    files = await batch_files(links, root, {"a": b"x", "b": b"y", "c": b"# c", "d": b"# d", "e": b"# e"})
    drive = complete_drive(files)
    docs = Docs()
    docs.list_blocks = AsyncMock(return_value=[])
    t = task(root, sync_mode=mode, delete_policy="strict")
    for expected in (2, 4, 5, 5):
        runner = new_runner(links, drive, docs=docs)
        runner._run_upload_paths = AsyncMock(
            side_effect=AssertionError("automatic review cannot start a transfer")
        )
        runner._prefill_links_from_cloud = AsyncMock(side_effect=AssertionError("no recursive prefill"))
        if mode == "upload_only":
            await runner.run_scheduled_upload(t)
        else:
            await runner.run_scheduled_download(t)
        state = runner.get_status(t.id)
        assert state.failed_files == 0, state.last_error
        assert docs.list_blocks.await_count == expected
        if expected < 5:
            assert state.state == "needs_review" and state.review_files == 7 - expected
        assert len(state.last_files) < 9
        runner._run_upload_paths.assert_not_awaited()
        runner._prefill_links_from_cloud.assert_not_awaited()
    assert [x.args[0] for x in docs.list_blocks.await_args_list] == list("abcde")
    pending = await links.pending_reviews(t.id)
    assert len(pending) == 2 and all(
        x.review_result == "review_required" and x.review_checked_at for x in pending
    )
    assert (root / "a.md").read_bytes() == b"x"
    assert (root / "b.md").read_bytes() == b"y"
    assert not list((root).glob("**/.larksync*"))


async def test_automatic_upload_only_subtree_requires_no_download_or_reconciliation(tmp_path, links):
    from src.services.sync_path_mode import PathSyncRule

    root = tmp_path / "w"
    path = await pending_file(links, root)
    await links.upsert_link(
        str(path),
        "id",
        "docx",
        "task",
        local_hash=fingerprint(path),
        local_size=4,
        local_mtime=path.stat().st_mtime,
        review_pending=True,
    )
    drive = complete_drive([node("id", "A", "docx")])
    drive.scan_folder = AsyncMock(side_effect=AssertionError("not a download"))
    runner = new_runner(links, drive)
    runner._run_additive_reconciliation_if_needed = AsyncMock(
        side_effect=AssertionError("unrelated write")
    )
    runner._process_pending_deletes = AsyncMock(
        side_effect=AssertionError("review cannot trigger deletes")
    )
    t = task(
        root,
        sync_mode="bidirectional",
        path_sync_rules=[PathSyncRule(path="A.md", kind="file", sync_mode="upload_only")],
    )
    await runner.run_scheduled_upload(t)
    assert not (await links.get_by_local_path(str(path))).review_pending
    assert runner.get_status("task").state == "success"
    drive.scan_folder.assert_not_awaited()
    runner._process_pending_deletes.assert_not_awaited()
    runner._run_additive_reconciliation_if_needed.assert_not_awaited()


@pytest.mark.parametrize("mode", ["upload_only", "download_only"])
async def test_fresh_event_or_cloud_change_interrupts_retry_delay(tmp_path, links, mode):
    root = tmp_path / "w"
    files = await batch_files(links, root, {"a": b"edited"})
    docs = Docs()
    docs.list_blocks = AsyncMock(return_value=[])
    t = task(root, sync_mode=mode)
    path = root / "a.md"
    for i in range(3):
        drive = complete_drive(files)
        runner = new_runner(links, drive, docs=docs)
        if mode == "upload_only":
            if i == 2:
                path.write_bytes(b"# a")
                runner._pending_uploads[t.id] = {str(path): 1}
            await runner.run_scheduled_upload(t)
        else:
            if i == 2:
                files[0].modified_time = "1800000000"
                path.write_bytes(b"# a")
                runner = new_runner(links, complete_drive(files), docs=docs)
            await runner.run_scheduled_download(t)
        assert docs.list_blocks.await_count == (2 if i == 2 else 1)
    assert not (await links.get_by_local_path(str(path))).review_pending


async def test_failed_item_does_not_starve_unseen_docs_and_manual_bypasses_delay(
    tmp_path, links, monkeypatch
):
    from src.services import review_flow

    monkeypatch.setattr(review_flow, "REVIEW_BATCH_SIZE", 1, raising=False)
    root = tmp_path / "w"
    files = await batch_files(links, root, {"a": b"# a", "b": b"# b"})
    docs = Docs()
    docs.list_blocks = AsyncMock(side_effect=[TimeoutError("test failure"), [], []])
    t = task(root, sync_mode="upload_only")
    runner = new_runner(links, complete_drive(files), docs=docs)
    await runner.run_scheduled_upload(t)
    assert runner.get_status("task").failed_files == 1
    await runner.run_scheduled_upload(t)
    assert [x.args[0] for x in docs.list_blocks.await_args_list] == ["a", "b"]
    first = (await links.pending_reviews(t.id))[0]
    assert first.cloud_token == "a" and first.review_result == "failed"
    before = runner.get_status("task")
    assert before.state == "needs_review"
    await runner.run_task(t)
    assert not await links.pending_reviews(t.id)
    assert docs.list_blocks.await_count == 3
    assert (await links.get_by_local_path(first.local_path)).review_checked_at is None


async def test_watcher_edit_after_a_positive_review_takes_a_new_pass(tmp_path, links):
    root = tmp_path / "w"
    files = await batch_files(links, root, {"a": b"# a"})
    path = root / "a.md"
    runner = new_runner(links, complete_drive(files))
    t = task(root, sync_mode="upload_only")
    await runner.run_scheduled_upload(t)
    assert not (await links.get_by_local_path(str(path))).review_pending
    path.write_bytes(b"# b")
    runner._pending_uploads["task"] = {str(path): 1}
    runner._run_upload_paths = AsyncMock()
    await runner.run_scheduled_upload(t)
    runner._run_upload_paths.assert_awaited_once()
    assert runner._run_upload_paths.await_args.args[-1] == [path]


async def test_actionable_upgrade_summary_and_group_view_are_scoped_and_read_only(
    tmp_path, links, monkeypatch
):
    import httpx
    from fastapi import FastAPI
    from src.api import file_workspace as api
    from src.api import sync_tasks as sync
    from src.core.account_context import account_scope

    root = tmp_path / "work"
    await batch_files(links, root, {"a": b"# a", "b": b"b", "c": b"c", "d": b"d"})
    for name, state in zip("bcd", ("review_required", "identity_review", "failed"), strict=True):
        link = await links.get_by_local_path(str(root / (name + ".md")))
        await links.record_review_attempt(link, state, 42)
    for name in ("original.xlsx", "shared.xlsx", "ignore/old.xlsx"):
        await links.upsert_link(str(root / name), "sensitive", "sheet", "task")
    await links.upsert_link(str(root / "other.pdf"), "sensitive", "file", "task")
    await links.upsert_link(str(root / "excluded.pdf"), "sensitive", "file", "another-task")
    await links.upsert_link(str(root / "ignore/x.md"), "p", "docx", "task", review_pending=True)
    with account_scope("another-account"):
        await links.upsert_link(
            str(root / "other-account.md"), "sensitive", "docx", "task", review_pending=True
        )
    monkeypatch.setattr(
        sync.service, "get_task", AsyncMock(return_value=task(root, ignored_subpaths=["ignore"]))
    )
    monkeypatch.setattr(sync.runner, "_link_service", links)
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test.local"
    ) as client:
        url = "/sync/tasks/task/files"
        resp = await client.get(url + "?pending=true&limit=1")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["reviews"] == dict(
            waiting=1, review_required=1, identity_review=1, failed=1, shared=1
        )
        assert payload["has_more"] and payload["items"][0]["review_result"] is None
        for state, name in zip(
            ("waiting", "review_required", "identity_review", "failed"), "abcd", strict=True
        ):
            payload = (await client.get(url, params={"review": state})).json()
            assert [item["path"] for item in payload["items"]] == [name + ".md"]
            assert not payload["has_more"]
        res = await client.get(url, params={"review": "shared", "q": "original"})
        assert res.json()["groups"] == [{"kind": "sheet", "paths": ["original.xlsx", "shared.xlsx"]}]
        assert res.json()["items"] == []
        assert "sensitive" not in res.text and str(root) not in res.text
        assert (await client.get(url + "?review=invalid")).status_code == 422


async def test_text_only_review_does_not_read_all_task_links_and_preview_agrees(
    tmp_path, links, monkeypatch
):
    from src.services.file_workspace import FileWorkspace
    from src.services.legacy_documents import LegacyDocuments

    root = tmp_path / "w"
    path = await pending_file(links, root, b"\xef\xbb\xbf# id\n")

    async def never(*args, **kwargs):
        raise AssertionError("not needed")
        yield

    monkeypatch.setattr(links, "iter_by_task", never)
    t = upload_task(root)
    link = await links.get_by_local_path(str(path))
    ws = FileWorkspace(t, links)
    bound = await ws.resolve("A.md", ws.row(link).binding)
    preview = await LegacyDocuments(ws, Docs(), FakeTranscoder()).inspect(bound, {})
    assert preview.transport_only and not preview.verified
    result = await review_binding(
        t, link, links, complete_drive([node("id", "A", "docx")]), Docs(), FakeTranscoder()
    )
    assert result.status == "reviewed"


async def test_early_upload_check_records_observed_cloud_time_for_a_later_download(tmp_path, links):
    root = tmp_path / "w"
    files = await batch_files(links, root, {"a": b"edited"})
    t = task(root, sync_mode="bidirectional", delete_policy="off")
    runner = new_runner(links, complete_drive(files))
    await runner.run_scheduled_upload(t)
    link = (await links.pending_reviews(t.id))[0]
    assert link.review_seen_mtime == 1700000000
    assert link.cloud_mtime == 2
    files[0].modified_time = "1800000000"
    (root / "a.md").write_bytes(b"# a")
    await new_runner(links, complete_drive(files)).run_scheduled_download(t)
    assert not await links.pending_reviews(t.id)


@pytest.mark.parametrize("live", ["renamed", "shortcut", "duplicate", "cross_branch"])
async def test_same_title_inside_duplicated_ancestors_requires_unique_live_owner(tmp_path, links, live):
    from src.services.drive_service import DriveFile, DriveFileList

    root = tmp_path / "w"
    direct = root / "A"
    other = root / "B"

    def folder(name, key, parent="root"):
        return DriveFile(name=name, token=key, type="folder", parent_token=parent)

    cloud = {
        "root": [folder("A", "parent")],
        "parent": [
            DriveFile(
                name="note", type="docx", token="object", modified_time="1500", parent_token="parent"
            )
        ],
    }
    if live == "shortcut":
        cloud["root"].append(
            DriveFile(
                name="B",
                token="pointer",
                type="shortcut",
                parent_token="root",
                shortcut_info={"target_type": "folder", "target_token": "parent"},
            )
        )
    if live == "duplicate":
        cloud["root"].append(folder("B", "parent"))
    if live == "cross_branch":
        cloud["root"] = [folder("A", "first"), folder("B", "second")]
        cloud["first"] = [folder("Nested", "parent", "first")]
        cloud["second"] = [folder("Nested", "parent", "second")]
        direct = direct / "Nested"
        other = other / "Nested"
    for parent in (direct, other):
        parent.mkdir(parents=True)
        p = parent / "note.md"
        p.write_bytes(b"# object")
        await links.upsert_link(
            str(p), "object", "docx", "task", cloud_parent_token="parent", review_pending=True
        )

    async def pages(key, page_token=None):
        items = cloud[key]
        if len(items) > 1 and page_token is None:
            return DriveFileList(files=items[:1], has_more=True, next_page_token="more")
        return DriveFileList(files=items[1:] if page_token else items)

    drive = complete_drive([])
    drive.list_files = pages
    t = upload_task(root)
    for parent in (direct, other):
        entry = await links.get_by_local_path(str(parent / "note.md"))
        result = await review_binding(t, entry, links, drive, Docs(), FakeTranscoder())
        accepted = parent == direct and live in {"renamed", "shortcut"}
        assert result.status == ("reviewed" if accepted else "identity_review")
        assert (await links.get_by_local_path(entry.local_path)).review_pending != accepted


async def test_live_folder_ambiguity_blocks_descendants_but_allows_siblings(tmp_path, links):
    from src.services.drive_service import DriveFile, DriveFileList, DriveService

    class Drive(DriveService):
        def __init__(self):
            pass

        async def list_files(self, key, **kwargs):
            if key == "root":
                return DriveFileList(
                    files=[
                        DriveFile(name=name, token=token, type="folder", parent_token="root")
                        for name, token in [("A", "amb"), ("B", "amb"), ("C", "good")]
                    ]
                )
            return DriveFileList(
                files=[
                    DriveFile(
                        name="sample",
                        type="docx",
                        token="doc" + key,
                        parent_token=key,
                        modified_time="1500",
                    )
                ]
            )

    root = tmp_path / "w"
    root.mkdir()
    runner = new_runner(links, Drive())
    await runner.run_task(task(root, sync_mode="download_only", delete_policy="off"))
    state = runner.get_status("task")
    assert (root / "C" / "sample.md").exists()
    assert not (root / "A" / "sample.md").exists() and not (root / "B" / "sample.md").exists()
    assert state.protected_files and state.state == "needs_review"


@pytest.mark.parametrize("exists", [True, False])
async def test_missing_and_stale_aliases_get_actionable_progress_until_live_return(
    tmp_path, links, exists
):
    root = tmp_path / "w"
    path = await pending_file(links, root)
    alias = root / "Retired.md"
    alias.write_bytes(b"old")
    await links.upsert_link(
        str(alias), "id", "docx", "task", review_pending=True, cloud_parent_token="root"
    )
    t = task(root, sync_mode="download_only", delete_policy="off")
    drive = complete_drive([node("id", "A", "docx")] if exists else [])
    await new_runner(links, drive).run_scheduled_download(t)
    pending = await links.pending_reviews("task")
    assert {Path(x.local_path).name: x.review_result for x in pending} == (
        {"Retired.md": "identity_review"}
        if exists
        else {"A.md": "identity_review", "Retired.md": "identity_review"}
    )
    again = new_runner(links, drive)
    await again.run_scheduled_download(t)
    assert again.get_status("task").state == "needs_review"
    assert (await links.pending_reviews("task")) == pending
    if not exists:
        await new_runner(links, complete_drive([node("id", "A", "docx")])).run_scheduled_download(t)
        assert not (await links.get_by_local_path(str(path))).review_pending
    assert alias.read_bytes() == b"old"
    assert path.read_bytes() == b"# id"


@pytest.mark.parametrize("live", [True, False])
async def test_duplicate_grandparent_guards_even_a_file_claimed_in_one_path_only(tmp_path, links, live):
    from src.services.drive_service import DriveFile, DriveFileList

    root = tmp_path / "w"
    own = root / "a" / "same"
    other = root / "b" / "same"
    for d in (own, other):
        d.mkdir(parents=True)
        await links.upsert_link(str(d), "parent", "folder", "task", cloud_parent_token=d.parent.name)
    cloud = {
        "root": [DriveFile(name=key, token=key, type="folder") for key in ("a", "b")],
        "parent": [DriveFile(name="file", token="id", type="docx", modified_time="1500")],
    }
    for key in ("a", "b"):
        cloud[key] = (
            [DriveFile(name="same", token="parent", type="folder", parent_token=key)]
            if key == "a" or live
            else []
        )

    async def pages(key, page_token=None):
        return DriveFileList(files=cloud[key])

    drive = complete_drive([])
    drive.list_files = pages
    path = own / "file.md"
    path.write_bytes(b"# id")
    entry = await links.upsert_link(
        str(path), "id", "docx", "task", cloud_parent_token="parent", review_pending=True
    )
    result = await review_binding(upload_task(root), entry, links, drive, Docs(), FakeTranscoder())
    assert result.status == ("identity_review" if live else "reviewed")
    assert (await links.get_by_local_path(str(path))).review_pending == live


@pytest.mark.parametrize("interrupt", ["error", "cancel", "new_edit"])
async def test_review_does_not_consume_a_waiting_transfer_on_interrupt_or_new_edit(
    tmp_path, links, interrupt
):
    import asyncio

    root = tmp_path / "w"
    files = await batch_files(links, root, {"a": b"# a"})
    path = root / "edited.txt"
    path.write_bytes(b"edited")
    runner = new_runner(links, complete_drive(files))
    t = task(root, sync_mode="upload_only")
    runner.queue_local_change(t.id, path, changed_at=1)
    runner._run_upload_paths = AsyncMock()

    async def interrupted(*args):
        if interrupt == "cancel":
            raise asyncio.CancelledError()
        if interrupt == "error":
            raise RuntimeError("review checkpoint unavailable")
        runner.queue_local_change(t.id, path, changed_at=2)

    runner._review_upload_batch = interrupted
    if interrupt == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await runner.run_scheduled_upload(t)
    else:
        await runner.run_scheduled_upload(t)
    assert runner._pending_uploads[t.id][str(path)] == (2 if interrupt == "new_edit" else 1)
    runner._run_upload_paths.assert_not_awaited()

    runner._review_upload_batch = AsyncMock()
    await runner.run_scheduled_upload(t)
    runner._run_upload_paths.assert_awaited_once()
    assert runner._run_upload_paths.await_args.args[-1] == [path]
