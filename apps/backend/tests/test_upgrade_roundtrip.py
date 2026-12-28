"""Exercise the next real operation after upgrading or publishing, including a fresh runner."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from src.services.desktop_standby import DesktopStandby
from src.services.docx_revision import active_write
from src.services.drive_service import DriveFile
from src.services.file_uploader import UploadResult
from src.services.file_workspace import FileWorkspace
from src.services.legacy_documents import LegacyDocuments
from src.services.review_flow import review_binding
from src.services.sync_runner import SyncTaskRunner
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import fingerprint
from test_legacy_file_bindings import Docs, isolated_links, node, task  # noqa: F401
from test_legacy_review_regressions import complete_drive
from test_sync_runner import FakeTranscoder
from test_upgrade_review_flow import new_runner, pending_file

pytestmark = pytest.mark.asyncio


def deleted(p):
    return SimpleNamespace(
        event_type="deleted", src_path=str(p), dest_path=None, is_directory=False, timestamp=time.time()
    )


@pytest.mark.parametrize("via_upload", [False, True])
@pytest.mark.parametrize("name", ["A.bin", "A.md"])
async def test_upload_only_can_delete_a_verified_publication(tmp_path, links, via_upload, name):
    root = tmp_path / "w"
    root.mkdir()
    p = root / name
    p.write_bytes(b"data")
    digest = hashlib.sha256(b"data").hexdigest()
    drive = complete_drive([])
    drive.delete_file = AsyncMock()
    uploader = SimpleNamespace(
        publish_snapshot=AsyncMock(return_value=UploadResult("asset", digest, "v1"))
    )
    downloader = SimpleNamespace(matches_file=AsyncMock(return_value=True))
    runner = SyncTaskRunner(
        link_service=links,
        drive_service=drive,
        docx_service=Docs(),
        file_downloader=downloader,
        file_uploader=uploader,
        transcoder=FakeTranscoder(),
    )
    t = task(root, sync_mode="upload_only", delete_policy="strict", last_run_at=time.time())
    if via_upload:
        await runner.run_scheduled_upload(t)
        assert uploader.publish_snapshot.await_count == 1, [
            e.message for e in runner.get_status(t.id).last_files
        ]
    else:
        await links.upsert_link(
            str(p),
            "asset",
            "file",
            "task",
            local_hash=digest,
            local_size=4,
            cloud_mtime=1700000000,
            cloud_parent_token="root",
            cloud_name=name,
        )
    row = await links.get_by_local_path(str(p))
    assert row and row.local_hash == digest
    n = node("asset", name, "file", 1700000000)
    drive.list_files.return_value.files.append(DriveFile.model_validate(n.model_dump()))
    drive.files.append(n)
    p.rename(tmp_path / "elsewhere.bin")
    await runner._handle_local_event(t, deleted(p))
    assert drive.delete_file.await_count == 1


async def test_deletions_during_upload_are_not_consumed_by_an_earlier_scan(tmp_path, links):
    root = tmp_path / "w"
    root.mkdir()
    p = root / "old.bin"
    p.write_bytes(b"data")
    q = root / "new.bin"
    q.write_bytes(b"fresh")
    digest = hashlib.sha256(b"data").hexdigest()
    drive = complete_drive([node("asset", p.name, "file")])
    drive.delete_file = AsyncMock()
    downloader = SimpleNamespace(matches_file=AsyncMock(return_value=True))
    runner = SyncTaskRunner(
        link_service=links,
        drive_service=drive,
        docx_service=Docs(),
        file_downloader=downloader,
        file_uploader=SimpleNamespace(),
        transcoder=FakeTranscoder(),
    )
    t = task(root, sync_mode="upload_only", delete_policy="strict", last_run_at=time.time())
    await links.upsert_link(
        str(p),
        "asset",
        "file",
        "task",
        local_hash=digest,
        local_size=4,
        local_mtime=p.stat().st_mtime,
        cloud_mtime=1700000000,
        cloud_parent_token="root",
        cloud_name=p.name,
    )
    seen = []

    async def moved(*args, **kwargs):
        if not p.exists():
            return
        p.rename(tmp_path / "moved.bin")
        await runner._handle_local_event(t, deleted(p))
        seen.append(t.id in runner._recheck_deletes)

    runner._upload_orchestration_service._upload_path = AsyncMock(side_effect=moved)
    await runner.run_scheduled_upload(t)
    after = t.id in runner._recheck_deletes
    assert seen == [True], [e.message for e in runner.get_status(t.id).last_files]
    assert after
    await runner.run_scheduled_upload(t)
    assert drive.delete_file.await_count == 1


@pytest.mark.parametrize(
    "kind",
    ["unknown", "orphan", "sheet", "ordinary", "repeat_baseline", "stale_rev", "raced", "missing"],
)
async def test_automatic_download_requires_a_complete_monotonic_revision_after_upgrade(
    tmp_path, links, kind
):
    root = tmp_path / "w"
    docs = Docs()
    drive = complete_drive([node("id", "A", "docx")])
    base = dict(block_type=1, block_id="id", children=["b"])
    body = dict(
        block_type=2,
        block_id="b",
        parent_id="id",
        text={"elements": [{"text_run": {"content": "previous"}}]},
    )
    docs.list_blocks = AsyncMock(return_value=[base, body])
    path = await pending_file(links, root, b"previous\n")
    renderer = DocxTranscoder()
    t = task(root, sync_mode="bidirectional", last_run_at=time.time(), delete_policy="off")
    try:
        runner = new_runner(links, drive, docs=docs, projector=renderer)
        await runner.run_scheduled_upload(t)
        row = await links.get_by_local_path(str(path))
        assert not row.review_pending and row.cloud_revision.endswith("|r=11"), [
            e.status for e in runner.get_status(t.id).last_files
        ]
        docs.read_revision = AsyncMock(
            return_value=11 if kind == "repeat_baseline" else 10 if kind == "stale_rev" else 12
        )
        if kind == "raced":
            docs.read_revision = AsyncMock(side_effect=[13, 12, 12])
        if kind == "missing":
            docs.read_revision = AsyncMock(side_effect=[12, None, None])
        body["text"]["elements"][0]["text_run"]["content"] = "current"
        blocks = [base, body]
        if kind == "unknown":
            base["children"].append("x")
            blocks.append(
                dict(block_type=999, block_id="x", parent_id="id", unknown={"secret": "asset"})
            )
        if kind == "orphan":
            blocks.append(
                dict(
                    block_type=23,
                    block_id="x",
                    parent_id="id",
                    file={"token": "asset", "name": "other.pdf"},
                )
            )
        if kind == "sheet":
            base["children"].append("x")
            blocks.append(dict(block_type=30, block_id="x", parent_id="id", sheet={"token": "book_tab"}))
        docs.list_blocks = AsyncMock(return_value=blocks)
        r2 = new_runner(
            links, complete_drive([node("id", "A", "docx", 1700001222)]), docs=docs, projector=renderer
        )
        await r2.run_scheduled_download(t)
        after = await links.get_by_local_path(str(path))
        events = [e.status for e in r2.get_status(t.id).last_files]
        if kind == "ordinary":
            assert "downloaded" in events and path.read_text().strip() == "current"
        else:
            assert path.read_bytes() == b"previous\n" and "downloaded" not in events
            assert after.cloud_revision == row.cloud_revision
            if kind not in {"repeat_baseline", "missing", "raced"}:
                assert "identity_review" in events and not r2.get_status(t.id).failed_files
    finally:
        await renderer.close()


@pytest.mark.parametrize("has_review", [True, False])
async def test_tray_preserves_deletions_until_the_next_scan(tmp_path, links, has_review):
    root = tmp_path / "w"
    root.mkdir()
    p = root / "B.bin"
    p.write_bytes(b"data")
    digest = hashlib.sha256(b"data").hexdigest()
    drive = complete_drive([node("id", "A", "docx"), node("asset", p.name, "file")])
    drive.delete_file = AsyncMock()
    docs = Docs()
    runner = new_runner(links, drive, docs=docs)
    t = task(root, sync_mode="upload_only", delete_policy="strict", last_run_at=time.time())
    await links.upsert_link(
        str(p),
        "asset",
        "file",
        "task",
        local_hash=digest,
        local_size=4,
        local_mtime=p.stat().st_mtime,
        cloud_mtime=1700000000,
        cloud_parent_token="root",
        cloud_name=p.name,
    )
    key = (None, t.id, t.local_path)
    journal = SimpleNamespace(get=Mock(return_value=None), ack=Mock())
    worker = DesktopStandby(
        SimpleNamespace(
            state=SimpleNamespace(sync_runner=runner, sync_scheduler=SimpleNamespace(busy_slots=set()))
        ),
        journal,
    )

    async def moved(*args, **kwargs):
        p.rename(tmp_path / "moved.bin")
        await runner._handle_local_event(t, deleted(p))
        worker.unconfirmed[key] = 1
        return []

    if has_review:
        await pending_file(links, root)
        docs.list_blocks = AsyncMock(side_effect=moved)
        await runner.run_scheduled_upload(t)
        assert t.id in runner._recheck_deletes
    else:
        worker.unconfirmed[key] = 1
    worker._ack_finished()
    assert bool(worker.unconfirmed) == has_review
    if has_review:
        runner.cancel_task(t.id)
        worker._ack_finished()
        assert not worker.unconfirmed and t.id not in runner._recheck_deletes
    journal.ack.assert_called_once_with(key, 1)


@pytest.mark.parametrize("kind", ["missing", "mismatch", "present", "untouched", "asset_missing"])
async def test_downloading_references_after_upgrade_uses_live_identity(tmp_path, links, kind):
    root = tmp_path / "w"
    docs = Docs()
    drive = complete_drive([node("id", "A", "docx")])
    base = dict(block_type=1, block_id="id", children=["b"])
    body = dict(
        block_type=2,
        block_id="b",
        parent_id="id",
        text={"elements": [{"text_run": {"content": "previous"}}]},
    )
    docs.list_blocks = AsyncMock(return_value=[base, body])
    path = await pending_file(links, root, b"previous\n")

    async def download(file_token, target_dir, file_name, mtime):
        (target_dir / file_name).write_bytes(b"updated")

    files = SimpleNamespace(download=AsyncMock(side_effect=download))
    renderer = DocxTranscoder(file_downloader=files)
    t = task(root, sync_mode="bidirectional", last_run_at=time.time(), delete_policy="off")
    try:
        runner = new_runner(links, drive, docs=docs, projector=renderer)
        await runner.run_scheduled_upload(t)
        row = await links.get_by_local_path(str(path))
        assert not row.review_pending
        asset = root / "A.pdf"
        asset.write_bytes(b"data")
        await links.upsert_link(
            str(asset),
            "asset",
            "file",
            "task",
            local_hash=fingerprint(asset),
            local_size=4,
            local_mtime=asset.stat().st_mtime,
            cloud_parent_token="root",
            cloud_name="A.pdf",
            cloud_mtime=1700000000,
        )
        docs.read_revision = AsyncMock(return_value=12)
        remote = (
            "https://s.feishu.cn/"
            + ("docx" if kind == "mismatch" else "file")
            + "/asset"
            + ("" if kind == "mismatch" else "?v=99#page=8" if kind == "untouched" else "#page=8")
        )
        body["text"]["elements"] = [
            {"text_run": {"content": "PDF", "text_element_style": {"link": {"url": remote}}}}
        ]
        if kind == "asset_missing":
            body = dict(
                block_id="b", block_type=23, parent_id="id", file={"name": "A.pdf", "token": "asset"}
            )
        docs.list_blocks = AsyncMock(return_value=[base, body])
        cloud = [node("id", "A", "docx", 1700001222)]
        if kind not in ("missing", "asset_missing"):
            cloud.append(node("asset", "A.pdf", "file"))
        r2 = new_runner(links, complete_drive(cloud), docs=docs, projector=renderer)
        await r2.run_scheduled_download(t)
        txt = path.read_text()
        if kind == "present":
            assert txt == "[PDF](A.pdf#page=8)"
        elif kind == "asset_missing":
            assert "(A.pdf)" not in txt or asset.read_bytes() == b"updated"
        else:
            assert remote in txt
    finally:
        await renderer.close()


@pytest.mark.parametrize("actual", ["mapped", "unmapped", "sibling"])
@pytest.mark.parametrize("action", ["copy", "local"])
async def test_saved_comparison_preserves_the_referenced_version(tmp_path, links, actual, action):
    root = tmp_path / "w"
    docs = Docs()
    drive = complete_drive([node("id", "A", "docx")])
    docs.list_blocks = AsyncMock(
        return_value=[
            dict(block_type=1, block_id="id", children=["f"]),
            dict(block_type=23, block_id="f", parent_id="id", file={"token": "asset", "name": "B.pdf"}),
        ]
    )

    async def download(file_token, target_dir, file_name, mtime):
        (target_dir / file_name).write_bytes(b"cloud")

    files = SimpleNamespace(download=AsyncMock(side_effect=download))
    renderer = DocxTranscoder(file_downloader=files)
    try:
        root.mkdir()
        path = await pending_file(
            links, root / "sub" if actual == "sibling" else root, b"[B.pdf](refs/B.pdf)"
        )
        t = task(root, sync_mode="bidirectional", last_run_at=time.time(), delete_policy="off")
        ws = FileWorkspace(t, links)
        service = LegacyDocuments(ws, docs, renderer)
        row = ws.row(await links.get_by_local_path(str(path)))
        bound = await ws.resolve(row.path, row.binding)
        mapping = {"id": path}
        if actual != "unmapped":
            asset = root / "refs" / "B.pdf"
            asset.parent.mkdir()
            asset.write_bytes(b"local")
            await links.upsert_link(
                str(asset),
                "asset",
                "file",
                "task",
                local_hash=fingerprint(asset),
                local_size=5,
                cloud_parent_token="folder",
                cloud_name="B.pdf",
            )
            mapping["asset"] = asset
        kw = dict(manual=True, drive=drive, mtime=1700000000, cloud_parent="root", cloud_name="A")
        prev = await service.inspect(bound, mapping, **kw)
        assert prev.resources == 1 and not prev.resources_match
        report = await service.inspect(bound, mapping, proof=prev.proof, action=action, **kw)
        saved = Path(report.saved_path)
        href = saved.read_text().split("](")[-1].rstrip(")\r\n")
        ref = saved.parent / href
        assert ref.is_file() and ref.read_bytes() == b"cloud"
        if actual != "unmapped":
            assert asset.read_bytes() == b"local"
        if actual == "mapped" and action == "local":
            assert (await links.get_by_local_path(str(path))).publication_pending
            restarted = new_runner(links, drive, docs=docs)
            upload = AsyncMock()
            restarted._upload_orchestration_service._upload_path = upload
            await restarted.run_scheduled_upload(t)
            assert any(call.args[2] == path for call in upload.await_args_list)
            # The stub did not confirm publication. A newer server revision must
            # conflict even though only the embedded file's content differed.
            docs.read_revision = AsyncMock(return_value=12)
            docs.list_blocks = AsyncMock(
                return_value=[
                    dict(block_type=1, block_id="id", children=["b"]),
                    dict(
                        block_type=2,
                        block_id="b",
                        parent_id="id",
                        text={"elements": [{"text_run": {"content": "new"}}]},
                    ),
                ]
            )
            download = new_runner(
                links,
                complete_drive([node("id", "A", "docx", 1700001222)]),
                docs=docs,
                projector=renderer,
            )
            download._download_orchestration_service._add_conflict = AsyncMock()
            await download.run_scheduled_download(t)
            download._download_orchestration_service._add_conflict.assert_awaited_once()
            assert path.read_bytes() == b"[B.pdf](refs/B.pdf)"
            assert (await links.get_by_local_path(str(path))).publication_pending
    finally:
        await renderer.close()


@pytest.mark.parametrize("control", ["unmodified", "real_time", "concurrent"])
async def test_repeated_edits_use_recorded_revision_not_local_clock(tmp_path, links, control):
    root = tmp_path / "w"
    p = await pending_file(links, root)
    drive = complete_drive([node("id", "A", "docx")])
    docs = Docs()
    runner = new_runner(links, drive, docs=docs)
    t = task(root, sync_mode="upload_only", delete_policy="off", last_run_at=time.time())
    await runner.run_scheduled_upload(t)
    assert not (await links.get_by_local_path(str(p))).review_pending
    rev = [11]

    async def replace(*a, **kw):
        rev[0] += 1
        active_write().advance({"data": {"document_revision_id": rev[0]}})

    docs.read_revision = AsyncMock(side_effect=lambda *_: rev[0])
    docs.replace_document_content = AsyncMock(side_effect=replace)
    runner._markdown_upload_service._rebuild_block_state = AsyncMock()
    runner._markdown_upload_service._should_sync_md_cloud_mirror = lambda *_: False
    p.write_bytes(b"edit1")
    runner.queue_local_change(t.id, p, changed_at=1.0)
    await runner.run_scheduled_upload(t)
    row = await links.get_by_local_path(str(p))
    assert row.cloud_revision.endswith("|r=12"), [e.message for e in runner.get_status(t.id).last_files]
    if control == "real_time":
        await links.upsert_link(str(p), "id", "docx", "task", cloud_mtime=1700000000)
    if control == "concurrent":
        rev[0] = 13
    p.write_bytes(b"edit2")
    runner.queue_local_change(t.id, p, changed_at=2.0)
    await runner.run_scheduled_upload(t)
    final = await links.get_by_local_path(str(p))
    assert docs.replace_document_content.await_count == (1 if control == "concurrent" else 2)

    assert final.cloud_revision.endswith("|r=12" if control == "concurrent" else "|r=13")


@pytest.mark.parametrize(
    "kind",
    [
        "verify_live",
        "verify_missing",
        "verify_disappears",
        "copy_live",
        "copy_raw",
        "local_live",
        "cloud_missing",
    ],
)
async def test_pdf_reference_stays_reachable_in_the_actual_destination(tmp_path, links, kind):
    root = tmp_path / "w"
    drive = complete_drive([node("id", "A", "docx"), node("asset", "B.pdf", "file")])
    url = "https://example.feishu.cn/file/asset#page=17"
    blocks = [
        dict(block_type=1, block_id="id", children=["f"]),
        dict(
            block_type=2,
            block_id="f",
            parent_id="id",
            text={
                "elements": [
                    {"text_run": {"content": "doc", "text_element_style": {"link": {"url": url}}}}
                ]
            },
        ),
    ]
    pdf = root / "B.pdf"
    docs = Docs()
    docs.list_blocks = AsyncMock(return_value=blocks)

    async def rev(*_):
        if kind == "verify_disappears" and docs.read_revision.await_count == 2:
            pdf.rename(tmp_path / "other.pdf")
        return 11

    docs.read_revision = AsyncMock(side_effect=rev)
    renderer = DocxTranscoder()
    try:
        path = await pending_file(
            links, root, b"[doc](B.pdf#page=17)" if kind.startswith("verify") else b"other"
        )
        t = task(root, sync_mode="bidirectional")
        ws = FileWorkspace(t, links)
        service = LegacyDocuments(ws, docs, renderer)
        link = await links.get_by_local_path(str(path))
        row = ws.row(link)
        bound = await ws.resolve(row.path, row.binding)
        mapping = {"id": path}
        if kind != "copy_raw":
            if not kind.endswith("_missing"):
                pdf.write_bytes(b"local")
            await links.upsert_link(
                str(pdf),
                "asset",
                "file",
                "task",
                local_size=5,
                cloud_parent_token="root",
                cloud_name="B.pdf",
            )
            mapping["asset"] = pdf
        if kind.startswith("verify"):
            result = await review_binding(t, link, links, drive, docs, renderer)
            assert (result.status == "reviewed") == pdf.is_file()
        else:
            kw = dict(manual=True, drive=drive, mtime=1700000000, cloud_parent="root", cloud_name="A")
            prev = await service.inspect(bound, mapping, **kw)
            action = kind.split("_")[0]
            report = await service.inspect(bound, mapping, proof=prev.proof, action=action, **kw)
            saved = path if action == "cloud" else Path(report.saved_path)
            href = saved.read_text().split("](")[-1].rstrip(")\r\n")
            assert href == url
    finally:
        await renderer.close()
