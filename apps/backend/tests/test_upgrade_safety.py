"""Integrated regression cases using the actual projector, scheduler and problem store."""

from __future__ import annotations

import asyncio
import hashlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from src.db.models import NotificationRecord, ProblemRecord, SyncTask
from src.services.problem_service import ProblemService
from src.services.review_flow import review_binding
from src.services.sync_event_store import SyncEventRecord
from src.services.sync_run_event_service import SyncRunEventService
from src.services.transcoder import DocxTranscoder
from test_legacy_file_bindings import Docs, isolated_links, node, task  # noqa: F401
from test_legacy_review_regressions import complete_drive
from test_problem_service import _build_services, _insert_task
from test_upgrade_review_flow import new_runner, pending_file, upload_task

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("where", ["read", "inflight", "delete"])
async def test_pause_cancels_even_a_scheduled_preflight(tmp_path, links, where):
    w = tmp_path / "w"
    local = await pending_file(links, w)
    t = upload_task(w)
    docs = Docs()
    docs.list_blocks = AsyncMock(return_value=[])
    runner = new_runner(links, complete_drive([node("id", "A", "docx")]), docs=docs)
    orig = links.pending_reviews
    started = asyncio.Event()
    release = asyncio.Event()

    async def wrapped(*a, **kw):
        rows = await orig(*a, **kw)
        started.set()
        await release.wait()
        return rows

    async def delay(*a, **kw):
        started.set()
        await release.wait()
        return []

    if where in ("read", "delete"):
        links.pending_reviews = wrapped
    else:
        docs.list_blocks = AsyncMock(side_effect=delay)
    runner._has_pending_tombstones = AsyncMock(return_value=(where == "delete"))
    runner._run_upload_paths = AsyncMock()
    runner._run_additive_reconciliation_if_needed = AsyncMock()
    job = asyncio.create_task(runner.run_scheduled_upload(t))
    await asyncio.wait_for(started.wait(), timeout=10)
    runner.cancel_task(t.id)
    release.set()
    await asyncio.gather(job, return_exceptions=True)
    row = await links.get_by_local_path(str(local))

    assert (
        row.review_pending
        and not runner._run_upload_paths.await_count
        and (where == "inflight" or not docs.list_blocks.await_count)
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://example.feishu.cn/file/SyntheticFileId000000000123#page=17",
        "https://example.feishu.cn/file/SyntheticFileId000000000123?download=1",
        "https://unrelated.invalid/a?redirect=SyntheticFileId000000000123",
        "https://example.feishu.cn/file/SyntheticFileId0000000001234",
    ],
)
async def test_link_target_change_is_never_equivalent(tmp_path, links, url):
    w = tmp_path / "w"
    path = await pending_file(links, w, b"[A](A.pdf)\n")
    pdf = w / "A.pdf"
    pdf.write_bytes(b"local")
    await links.upsert_link(
        str(pdf), "SyntheticFileId000000000123", "file", "task", cloud_parent_token="root"
    )
    drive = complete_drive([node("id", "A", "docx")])
    docs = Docs()
    docs.list_blocks = AsyncMock(
        return_value=[
            dict(block_type=1, block_id="id", children=["b"]),
            dict(
                block_type=2,
                block_id="b",
                parent_id="id",
                text={
                    "elements": [
                        {"text_run": {"content": "A", "text_element_style": {"link": {"url": url}}}}
                    ]
                },
            ),
        ]
    )
    renderer = DocxTranscoder()
    try:
        row = await links.get_by_local_path(str(path))
        result = await review_binding(upload_task(w), row, links, drive, docs, renderer)
        pending = (await links.get_by_local_path(str(path))).review_pending

        assert pending and result.status != "reviewed"
    finally:
        await renderer.close()


@pytest.mark.parametrize("child", ["text", "pdf", "image"])
async def test_blank_heading_never_hides_descendants(tmp_path, links, child):
    root = tmp_path / "w"
    path = await pending_file(links, root, b"text\n")
    hidden = {
        "text": dict(block_type=2, text={"elements": [{"text_run": {"content": "more"}}]}),
        "pdf": dict(block_type=23, file={"token": "asset", "name": "other.pdf"}),
        "image": dict(block_type=27, image={"token": "img"}),
    }[child]
    docs = Docs()
    blocks = [
        dict(block_type=1, block_id="id", children=["b", "h"]),
        dict(
            block_type=2,
            block_id="b",
            parent_id="id",
            text={"elements": [{"text_run": {"content": "text"}}]},
        ),
        dict(block_type=3, block_id="h", parent_id="id", heading1={"elements": []}, children=["extra"]),
        dict(block_id="extra", parent_id="h", **hidden),
    ]
    docs.list_blocks = AsyncMock(return_value=blocks)
    offline = SimpleNamespace(download=AsyncMock(side_effect=OSError("offline")))
    renderer = DocxTranscoder(downloader=offline, file_downloader=offline)
    try:
        binding = await links.get_by_local_path(str(path))
        result = await review_binding(
            upload_task(root), binding, links, complete_drive([node("id", "A", "docx")]), docs, renderer
        )
        assert result.status != "reviewed"
        assert (await links.get_by_local_path(str(path))).review_pending
        # Also check the actual preview path. A warning alone must not hide the files.
        if child == "text":
            assert "more" in await renderer.to_markdown("id", blocks, base_dir=tmp_path)
        else:
            with pytest.raises(RuntimeError, match="下载失败"):
                await renderer.to_markdown("id", blocks, base_dir=tmp_path)
    finally:
        await renderer.close()


@pytest.mark.parametrize(
    ("text", "expected"),
    [("first\n\nlast", "first<br><br>last"), ("\nfirst", "<br>first"), ("first\n", "first<br>")],
)
async def test_table_keeps_authored_line_breaks(tmp_path, links, text, expected):
    root = tmp_path / "w"
    path = await pending_file(
        links,
        root,
        (
            "| "
            + expected.replace("<br><br>", "<br>").removeprefix("<br>").removesuffix("<br>")
            + " |\n| --- |\n"
        ).encode(),
    )
    docs = Docs()
    blocks = [
        dict(block_type=1, block_id="id", children=["t"]),
        dict(
            block_type=31,
            block_id="t",
            parent_id="id",
            table={"cells": ["c"], "property": {"row_size": 1, "column_size": 1}},
            children=["c"],
        ),
        dict(block_type=32, block_id="c", parent_id="t", children=["p"]),
        dict(
            block_type=2,
            block_id="p",
            parent_id="c",
            text={"elements": [{"text_run": {"content": text}}]},
        ),
    ]
    docs.list_blocks = AsyncMock(return_value=blocks)
    renderer = DocxTranscoder()
    try:
        result = await review_binding(
            upload_task(root),
            await links.get_by_local_path(str(path)),
            links,
            complete_drive([node("id", "A", "docx")]),
            docs,
            renderer,
        )
        assert result.status != "reviewed"
        assert (await links.get_by_local_path(str(path))).review_pending
        assert expected in await renderer.to_markdown("id", blocks, base_dir=tmp_path)
    finally:
        await renderer.close()


@pytest.mark.parametrize("target", ["present", "wrong_type", "renamed", "wrong_parent", "missing"])
async def test_auto_rewrite_only_for_a_proven_current_target(tmp_path, links, target):
    root = tmp_path / "w"
    path = await pending_file(links, root, b"[A](A.pdf#page=17)\n")
    pdf = root / "A.pdf"
    pdf.write_bytes(b"original")
    await links.upsert_link(str(pdf), "item", "file", "task", cloud_parent_token="root")
    other = node("item", "renamed" if target == "renamed" else "A.pdf", "file")
    if target == "wrong_parent":
        other.parent_token = "elsewhere"
    drive = complete_drive([node("id", "A", "docx")] + ([] if target == "missing" else [other]))
    docs = Docs()
    url = "https://team.feishu.cn/" + ("docx" if target == "wrong_type" else "file") + "/item#page=17"
    docs.list_blocks = AsyncMock(
        return_value=[
            dict(block_type=1, block_id="id", children=["b"]),
            dict(
                block_type=2,
                block_id="b",
                parent_id="id",
                text={
                    "elements": [
                        {"text_run": {"content": "A", "text_element_style": {"link": {"url": url}}}}
                    ]
                },
            ),
        ]
    )
    renderer = DocxTranscoder()
    try:
        result = await review_binding(
            upload_task(root), await links.get_by_local_path(str(path)), links, drive, docs, renderer
        )
        assert (result.status == "reviewed") == (target == "present")
        assert (await links.get_by_local_path(str(path))).review_pending == (target != "present")
    finally:
        await renderer.close()


async def test_sheet_preview_does_not_authorize_replacing_either_side(tmp_path, links):
    from src.services.file_workspace import FileWorkspace, WorkspaceError
    from src.services.legacy_documents import LegacyDocuments

    root = tmp_path / "w"
    path = await pending_file(links, root, "text\n\n内嵌表格（sheet_token: book_tab）".encode())
    docs = Docs()
    docs.list_blocks = AsyncMock(
        return_value=[
            dict(block_type=1, block_id="id", children=["t", "s"]),
            dict(
                block_type=2,
                block_id="t",
                parent_id="id",
                text={"elements": [{"text_run": {"content": "text"}}]},
            ),
            dict(block_type=30, block_id="s", parent_id="id", sheet={"token": "book_tab"}),
        ]
    )
    renderer = DocxTranscoder()
    ws = FileWorkspace(task(root, sync_mode="bidirectional"), links)
    row = ws.row(await links.get_by_local_path(str(path)))
    bound = await ws.resolve(row.path, row.binding)
    try:
        svc = LegacyDocuments(ws, docs, renderer)
        preview = await svc.inspect(bound, {})
        assert preview.projection_warning and not preview.can_upload and not preview.can_download
        for action in ("local", "cloud"):
            with pytest.raises(WorkspaceError):
                await svc.inspect(bound, {}, mtime=99, action=action, proof=preview.proof)
        assert (await links.get_by_local_path(str(path))).review_pending
    finally:
        await renderer.close()


async def test_plain_table_complete_and_rectangle_remains_automatic(tmp_path, links):
    root = tmp_path / "w"
    contents = b"| [p](report.pdf#page=4) |\n| --- |\n"
    path = await pending_file(links, root, contents)
    docs = Docs()
    docs.list_blocks = AsyncMock(
        return_value=[
            dict(block_type=1, block_id="id", children=["table"]),
            dict(
                block_type=31,
                block_id="table",
                parent_id="id",
                children=["cell"],
                table={"cells": ["cell"], "property": {"column_size": 1, "row_size": 1}},
            ),
            dict(block_type=32, block_id="cell", parent_id="table", children=["p"]),
            dict(
                block_type=2,
                block_id="p",
                parent_id="cell",
                text={
                    "elements": [
                        {
                            "text_run": {
                                "content": "p",
                                "text_element_style": {"link": {"url": "report.pdf#page=4"}},
                            }
                        }
                    ]
                },
            ),
        ]
    )
    r = DocxTranscoder()
    try:
        result = await review_binding(
            upload_task(root),
            await links.get_by_local_path(str(path)),
            links,
            complete_drive([node("id", "A", "docx")]),
            docs,
            r,
        )
        assert result.status == "reviewed"
        assert path.read_bytes() == contents
    finally:
        await r.close()


@pytest.mark.parametrize(
    "block",
    [
        "unknown",
        "orphan",
        "sheet",
        "sheet_timeout",
        "sheet_oversize",
        "table_extra",
        "duplicate_id",
        "missing_table_cell",
        "malformed_add_on",
    ],
)
async def test_incomplete_projection_keeps_unverified_history(tmp_path, links, block):
    root = tmp_path / "w"
    docs = Docs()
    drive = complete_drive([node("id", "A", "docx")])
    base = dict(block_type=1, block_id="id", children=["b", "x"])
    body = dict(
        block_type=2,
        block_id="b",
        parent_id="id",
        text={"elements": [{"text_run": {"content": "text"}}]},
    )
    blocks = [base, body]
    ref = "text"
    service = None
    if block in ("unknown", "orphan"):
        if block == "orphan":
            base["children"] = ["b"]
            blocks.append(
                dict(
                    block_type=23,
                    block_id="x",
                    parent_id="id",
                    file={"token": "extra", "name": "other.pdf"},
                )
            )
        else:
            blocks.append(
                dict(block_type=999, block_id="x", parent_id="id", unknown={"foo": "important"})
            )
    elif block.startswith("sheet"):
        blocks.append(dict(block_type=30, block_id="x", parent_id="id", sheet={"token": "book_tab"}))
        ref += "\n\n内嵌表格（sheet_token: book_tab）"
        if block == "sheet_timeout":
            service = SimpleNamespace(get_sheet_meta=AsyncMock(side_effect=TimeoutError("offline")))
        if block == "sheet_oversize":
            service = SimpleNamespace(
                get_sheet_meta=AsyncMock(return_value=SimpleNamespace(row_count=31, column_count=1)),
                get_values=AsyncMock(return_value=[["title"]]),
            )
            ref = "text\n\n| title |\n| --- |"
    elif block == "table_extra":
        blocks.extend(
            [
                dict(
                    block_type=31,
                    block_id="x",
                    parent_id="id",
                    table={"cells": ["h", "t"], "property": {"row_size": 1, "column_size": 1}},
                    children=["h", "t"],
                ),
                dict(block_type=32, block_id="h", parent_id="x", children=["ht"]),
                dict(block_type=32, block_id="t", parent_id="x", children=["file"]),
                dict(
                    block_type=2,
                    block_id="ht",
                    parent_id="h",
                    text={"elements": [{"text_run": {"content": "title"}}]},
                ),
                dict(
                    block_type=23,
                    block_id="file",
                    parent_id="t",
                    file={"token": "extra", "name": "other.pdf"},
                ),
            ]
        )
        ref += "\n\n| title |\n| --- |"
    elif block == "duplicate_id":
        base["children"] = ["b"]
        blocks.insert(
            1,
            dict(
                block_type=23, block_id="b", parent_id="id", file={"token": "extra", "name": "other.pdf"}
            ),
        )
    elif block == "missing_table_cell":
        blocks.extend(
            [
                dict(
                    block_type=31,
                    block_id="x",
                    parent_id="id",
                    table={"cells": ["absent"], "property": {"row_size": 1, "column_size": 1}},
                )
            ]
        )
        ref += "\n\n|  |\n| --- |"
    else:
        blocks.append(dict(block_type=40, block_id="x", parent_id="id", add_ons={"record": []}))
    docs.list_blocks = AsyncMock(return_value=blocks)
    path = await pending_file(links, root, (ref + "\n").encode("utf8"))
    renderer = DocxTranscoder(sheet_service=service)
    try:
        row = await links.get_by_local_path(str(path))
        result = await review_binding(upload_task(root), row, links, drive, docs, renderer)
        pending = (await links.get_by_local_path(str(path))).review_pending

        assert pending and result.status != "reviewed"
    finally:
        await renderer.close()


@pytest.mark.parametrize(
    ("url", "projected"),
    [
        ("https://team.feishu.cn/file/token#page=17", "A.pdf#page=17"),
        ("https://team.larksuite.com/file/token", "A.pdf"),
        ("https%3A%2F%2Fteam.feishu.cn%2Ffile%2Ftoken%23page%3D17", "A.pdf#page=17"),
        ("https://team.feishu.cn/file/token?download=1", None),
        ("https://team.feishu.cn.invalid/file/token", None),
        ("https://team.feishu.cn/file/token%23page=17", None),
        ("https://example.invalid/path%2Ftoken#p", None),
        ("https://team.feishu.cn/file/token/other", None),
        ("https://team.feishu.cn/file/faketoken", None),
        ("https://team.feishu.cn/file/token%2Fother", None),
        ("https://team.feishu.cn@unrelated.invalid/file/token", None),
        ("https://team.feishu.cn/file/token?a=1#page=17", None),
    ],
)
async def test_reference_identity_and_selectors_survive_conversion(tmp_path, url, projected):
    r = DocxTranscoder()
    try:
        blocks = [
            dict(block_type=1, block_id="id", children=["b"]),
            dict(
                block_type=2,
                block_id="b",
                parent_id="id",
                text={
                    "elements": [
                        {"text_run": {"content": "A", "text_element_style": {"link": {"url": url}}}}
                    ]
                },
            ),
        ]
        s = await r.to_markdown("id", blocks, base_dir=tmp_path, link_map={"token": tmp_path / "A.pdf"})
        assert s == f"[A]({projected or url})"
    finally:
        await r.close()


async def test_two_distinct_review_paths_must_never_form_one_incident(tmp_path):
    sessions, source, service = await _build_services(tmp_path)
    await _insert_task(sessions)

    def event(n, path, status):
        return SyncEventRecord(
            timestamp=n,
            task_id="task-1",
            task_name="sim",
            status=status,
            path="D:/Work/Marketing/" + path,
            message="历史核对读取失败 · 网络" if status == "failed" else "ok",
            run_id="sim",
        )

    await source.append_batch(
        [
            event(10, "straße.md", "failed"),
            event(11, "strasse.md", "failed"),
            event(12, "strasse.md", "review_required"),
        ]
    )
    await service.refresh_sources()
    async with sessions() as db:
        rows = (await db.scalars(select(ProblemRecord))).all()
        assert {(row.object_path, row.state) for row in rows} == {
            ("straße.md", "open"),
            ("strasse.md", "resolved"),
        }
        closed = next(row for row in rows if row.state == "resolved")
        assert closed.resolution_verification == "review_read_restored"
        assert (
            len(
                (
                    await db.scalars(
                        select(NotificationRecord).where(NotificationRecord.read_at.is_(None))
                    )
                ).all()
            )
            == 1
        )


@pytest.mark.parametrize("review", [True, False])
async def test_review_only_must_not_skip_next_additive_pass(tmp_path, links, review):
    root = tmp_path / "w"
    root.mkdir()
    nodes = [node("survivor", "saved.bin", "file", 1700000000)]
    if review:
        await pending_file(links, root)
        nodes.append(node("id", "A", "docx"))
    missing = root / "saved.bin"
    await links.upsert_link(
        str(missing),
        "survivor",
        "file",
        "task",
        local_hash=hashlib.sha256(b"data").hexdigest(),
        local_size=4,
        local_mtime=1700000000,
        cloud_parent_token="root",
        cloud_mtime=1700000000,
    )
    t = task(root, sync_mode="bidirectional", delete_policy="strict", last_run_at=time.time() - 500000)
    drive = complete_drive(nodes)
    drive.delete_file = AsyncMock()
    runner = new_runner(links, drive)

    async def mark(task_id, run_at):
        t.last_run_at = run_at

    runner._task_service = SimpleNamespace(mark_task_run=mark)
    runner._upload_orchestration_service._upload_path = AsyncMock()
    await runner.run_scheduled_upload(t)
    due = runner._needs_additive_reconciliation(t)
    new = root / "new.bin"
    new.write_bytes(b"new")
    runner.queue_local_change(t.id, new, 1)
    await runner.run_scheduled_upload(t)

    assert missing.exists() and not drive.delete_file.await_count and due


@pytest.mark.parametrize("which", ["different", "ignored", "read_success_different_content"])
async def test_notification(tmp_path, which):
    sessions, source, service = await _build_services(tmp_path)
    await _insert_task(sessions)

    def event(n, where, status, msg):
        return SyncEventRecord(
            timestamp=n,
            task_id="task-1",
            task_name="sim",
            status=status,
            path=where,
            message=msg,
            run_id="sim",
        )

    root = "D:/Work/Marketing/"
    await source.append_batch([event(10, root + "straße.md", "failed", "历史核对读取失败 · network")])
    await service.refresh_sources()
    if which == "ignored":
        async with sessions() as db:
            p = await db.scalar(select(ProblemRecord))
            p.state = "ignored"
            p.ignored_reason = "user"
            p.ignored_at = 10.5
            await db.commit()
    next_name = "strasse.md" if which == "different" else "straße.md"
    status = "review_required" if which == "read_success_different_content" else "reviewed"
    await source.append_batch([event(11, root + next_name, status, "ok")])
    await service.refresh_sources()
    async with sessions() as db:
        p = await db.scalar(select(ProblemRecord))
        note = await db.scalar(select(NotificationRecord))
        assert bool(note.read_at) == (which == "read_success_different_content")
        assert (
            p.state
            == {"different": "open", "ignored": "ignored", "read_success_different_content": "resolved"}[
                which
            ]
        )


@pytest.mark.parametrize("cloud", ["text  ", " text", "text\n\n"])
async def test_real_renderer_preserves_significant_whitespace(tmp_path, links, cloud):
    root = tmp_path / "w"
    path = await pending_file(links, root, b"text\n")
    docs = Docs()
    drive = complete_drive([node("id", "A", "docx")])
    docs.list_blocks = AsyncMock(
        return_value=[
            dict(block_type=1, block_id="id", children=["b"]),
            dict(
                block_type=2,
                block_id="b",
                parent_id="id",
                text={"elements": [{"text_run": {"content": cloud}}]},
            ),
        ]
    )
    renderer = DocxTranscoder()
    try:
        row = await links.get_by_local_path(str(path))
        result = await review_binding(upload_task(root), row, links, drive, docs, renderer)
        pending = (await links.get_by_local_path(str(path))).review_pending

        assert pending and result.status != "reviewed"
    finally:
        await renderer.close()


@pytest.mark.parametrize("kind", ["partial_sheet", "partial_blank", "still_bad", "recovered"])
async def test_preview_does_not_prove_failed_resource_reads_have_recovered(tmp_path, links, kind):
    root = tmp_path / "w"
    path = await pending_file(links, root, b"hello")
    t = task(root, sync_mode="bidirectional", delete_policy="off", last_run_at=time.time())
    sessions = links._session_maker
    async with sessions() as db:
        db.add(
            SyncTask(
                id="task",
                name="test",
                local_path=str(root),
                cloud_folder_token="root",
                sync_mode="bidirectional",
                update_mode="full",
                md_sync_mode="enhanced",
                owner_device_id="synthetic",
                is_test=True,
                enabled=True,
                created_at=1.0,
                updated_at=1.0,
            )
        )
        await db.commit()
    source = SyncRunEventService(sessions)
    svc = ProblemService(sessions)
    drive = complete_drive([node("id", "A", "docx")])
    docs = Docs()
    base = dict(block_type=1, block_id="id", children=["f"])
    blocks = [
        base,
        dict(block_type=23, block_id="f", parent_id="id", file={"token": "asset", "name": "B.pdf"}),
    ]
    docs.list_blocks = AsyncMock(return_value=blocks)
    files = SimpleNamespace(download=AsyncMock(side_effect=TimeoutError("pdf")))
    renderer = DocxTranscoder(
        file_downloader=files,
        downloader=SimpleNamespace(download=AsyncMock(side_effect=TimeoutError("pdf"))),
    )

    async def check(at):
        row = await links.get_by_local_path(str(path))
        result = await review_binding(t, row, links, drive, docs, renderer)
        await source.append_batch(
            [
                SyncEventRecord(
                    timestamp=at,
                    task_id="task",
                    task_name="sim",
                    status=result.status,
                    path=str(path),
                    message=result.message,
                    run_id="sim",
                )
            ]
        )
        await svc.refresh_sources()
        return result.status

    try:
        initial = await check(10)
        assert initial == "failed" and files.download.await_count == 1

        async def healthy(file_token, target_dir, file_name, mtime):
            (target_dir / file_name).write_bytes(b"cloud")

        if kind == "recovered":
            files.download.side_effect = healthy
        elif kind.startswith("partial"):
            docs.read_revision = AsyncMock(return_value=12)
            base["children"].append("x")
            if kind == "partial_sheet":
                blocks.append(dict(block_type=30, block_id="x", parent_id="id", sheet={"token": "work"}))
            else:
                blocks.append(dict(block_type=2, block_id="x", parent_id="id", text={"elements": []}))
        final = await check(20)
        if kind.startswith("partial"):
            assert final == "identity_review" and files.download.await_count == 1
        await svc.reconcile_current_state()
        async with sessions() as db:
            issue = await db.scalar(select(ProblemRecord))
            note = await db.scalar(select(NotificationRecord))
            if kind == "recovered":
                assert issue.state == "resolved"
            else:
                assert issue.state == "open" and not note.read_at
    finally:
        await renderer.close()
