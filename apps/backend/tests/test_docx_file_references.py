"""Regression cases for repeat publication. All storage and APIs are synthetic."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services.docx_parser import DocxParser, decode_link
from src.services.docx_revision import write_session
from src.services.docx_service import ConvertResult, DocxService
from src.services.drive_service import DriveFile, DriveFileList, DriveMeta
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_path_mode import PathSyncRule
from src.services.sync_task_service import SyncTaskItem
from src.services.transcoder import DocxTranscoder

pytestmark = pytest.mark.asyncio
BASE = "https://example.feishu.cn/file/original"
NAME = "A%20%231%282%29.pdf"


def fixture(root: Path):
    task = SyncTaskItem("t", None, str(root), "folder", None, None, "bidirectional", "auto", True, 0, 0)
    path = root / "A #1(2).pdf"
    path.write_bytes(b"one")
    link = SyncLinkItem(
        str(path), "original", "file", "t", 1, "folder",
        local_hash=sha256(b"one").hexdigest(), local_size=3, cloud_name=path.name,
    )
    links = SimpleNamespace(get_by_local_path=AsyncMock(return_value=link))
    entry = DriveFile(name=path.name, token="original", type="file", url=BASE, parent_token="folder")
    drive = SimpleNamespace(
        list_files=AsyncMock(return_value=DriveFileList(files=[entry])),
        matches_file=AsyncMock(return_value=True),
        batch_query_metas=AsyncMock(return_value={}),
    )
    return task, path, link, links, drive


async def prepare(md, root, task, links, drive):
    from src.services.docx_references import ReferencePlan
    return await ReferencePlan.prepare(md, root, task, links, drive)


def fake_conversion(text, **kwargs):
    return ConvertResult(["b"], [text_block("b", text)])


def text_block(key, text):
    return {"block_type": 2, "block_id": key, "text": {"elements": [{"text_run": {"content": text}}]}}


def converted_links(blocks):
    return [
        (run["content"], decode_link(run["text_element_style"]["link"]["url"]))
        for block in blocks for el in block.get("text", {}).get("elements", []) if (run := el.get("text_run"))
        if run.get("text_element_style", {}).get("link")
    ]


async def test_without_evidence_never_sends_local_file_to_attachment_endpoint(tmp_path):
    doc = DocxService(client=object())
    doc.convert_markdown = AsyncMock(side_effect=fake_conversion)
    fixture(tmp_path)
    with pytest.raises(RuntimeError, match="原件"):
        await doc.convert_markdown_with_images(f"[p]({NAME}#page=6)", "doc", base_path=tmp_path)
    doc.convert_markdown.assert_not_awaited()
    assert not hasattr(doc._block_create_service, "_file_uploader")


@pytest.mark.parametrize("markup", ['<img src="report.pdf">', '![plan](note.md)'])
async def test_non_images_cannot_use_the_image_upload_path(tmp_path, markup):
    (tmp_path / "note.md").write_bytes(b"markdown")
    (tmp_path / "report.pdf").write_bytes(b"synthetic")
    doc = DocxService(client=object())
    doc.convert_markdown = AsyncMock(side_effect=fake_conversion)
    with pytest.raises(RuntimeError, match="图片"):
        await doc.convert_markdown_with_images(markup, "doc", base_path=tmp_path)
    doc.convert_markdown.assert_not_awaited()


async def test_four_documents_and_rebuilds_preserve_all_page_links(tmp_path):
    task, path, _, links, drive = fixture(tmp_path)
    md = "| page |\n| --- |\n" + "".join(f"| [p{i}](./{NAME}#page={i}) |\n" for i in range(1, 232))
    doc = DocxService(client=object())
    doc.convert_markdown = AsyncMock(side_effect=fake_conversion)
    doc.read_revision = AsyncMock(return_value=7)
    for index in range(4):
        for revision in range(2):
            title = f"rev {revision}\n"
            plan = await prepare(title + md, tmp_path, task, links, drive)
            async with write_session(doc, f"doc{index}", None, task=task, references=plan):
                result = await doc.convert_markdown_with_images(title + md, f"doc{index}", base_path=tmp_path)
            assert not result.file_paths
            assert converted_links(result.blocks) == [(f"p{i}", f"{BASE}#page={i}") for i in range(1, 232)]
            rewrite = DocxTranscoder(downloader=object(), file_downloader=object())._build_link_rewriter(
                tmp_path, {"original": path}
            )
            parser = DocxParser(result.blocks, link_rewriter=rewrite)
            roundtrip = "".join(parser._format_text_run(el["text_run"]) for el in result.blocks[0]["text"]["elements"])
            assert roundtrip == title + md.replace("./A", "A")
    assert drive.matches_file.await_count == 8
    assert links.get_by_local_path.await_count == 8
    assert not hasattr(doc._block_create_service, "_file_uploader")


async def test_local_file_uri_and_absolute_drive_path_share_one_original(tmp_path):
    task, path, _, links, drive = fixture(tmp_path)
    absolute = quote(path.as_posix(), safe="/:")
    markdown = f"[x](<{absolute}#page=3>) [y](<{path.as_uri()}#page=4>)"
    plan = await prepare(markdown, tmp_path, task, links, drive)
    doc = DocxService(client=object())
    doc.read_revision = AsyncMock(return_value=7)
    doc.convert_markdown = AsyncMock(side_effect=fake_conversion)
    async with write_session(doc, "doc", None, task=task, references=plan):
        result = await doc.convert_markdown_with_images(markdown, "doc", base_path=tmp_path)
    assert converted_links(result.blocks) == [("x", BASE + "#page=3"), ("y", BASE + "#page=4")]
    drive.matches_file.assert_awaited_once()


async def test_windows_drive_letter_is_not_an_external_url_scheme(tmp_path, monkeypatch):
    from src.services.docx_references import DocxMarkdownAssetService, local_references

    monkeypatch.setattr(DocxMarkdownAssetService, "resolve_image_path", lambda _ref, _base: tmp_path / "item.pdf")
    sample = r"[p](D:/docs/item.pdf#page=3) [q](C:\files\item.pdf#page=4) [r](https://example.invalid/a.pdf)"
    assert [x.suffix for x in local_references(sample, tmp_path)] == ["#page=3", "#page=4"]


@pytest.mark.parametrize("fault", [
    "missing", "unbound", "wrong_task", "wrong_account", "shortcut", "review", "wrong_name", "wrong_token",
    "local_change", "cloud_change", "ignored", "outside", "download_only", "foreign_url", "query", "unsafe_fragment",
])
async def test_no_name_based_rebinding_or_attachment_fallback(tmp_path, fault):
    root = tmp_path / "root"
    root.mkdir()
    task, path, link, links, drive = fixture(root)
    entry = drive.list_files.return_value.files[0]
    ref = NAME + "#page=3"
    if fault == "missing":
        path.unlink()
    elif fault == "unbound":
        links.get_by_local_path.return_value = None
    elif fault == "wrong_task":
        links.get_by_local_path.return_value = replace(link, task_id="other")
    elif fault == "wrong_account":
        links.get_by_local_path.return_value = replace(link, account_id="other")
    elif fault == "shortcut":
        links.get_by_local_path.return_value = replace(link, via_shortcut=True)
    elif fault == "review":
        links.get_by_local_path.return_value = replace(link, review_pending=True)
    elif fault == "wrong_name":
        entry.name = "other.pdf"
    elif fault == "wrong_token":
        entry.url = BASE + "x"
    elif fault == "foreign_url":
        entry.url = "https://feishu.cn.example.org/file/original"
    elif fault == "local_change":
        path.write_bytes(b"two")
    elif fault == "cloud_change":
        drive.matches_file.return_value = False
    elif fault == "ignored":
        task.ignored_subpaths = [path.name]
    elif fault == "outside":
        ref = "../" + ref
    elif fault == "download_only":
        task.path_sync_rules = [PathSyncRule(kind="file", path=path.name, sync_mode="download_only")]
    elif fault == "query":
        ref = NAME + "?redirect=other#page=6"
    elif fault == "unsafe_fragment":
        ref += "&other=1"
    with pytest.raises(RuntimeError):
        await prepare(f"[p]({ref})", root, task, links, drive)
    if fault in {"outside", "download_only", "ignored", "unbound", "wrong_account", "wrong_task"}:
        drive.list_files.assert_not_awaited()


async def test_alias_and_fenced_example_do_not_steal_first_occurrence(tmp_path):
    task, path, link, links, drive = fixture(tmp_path)
    drive.list_files.return_value.files[0].url = None
    drive.batch_query_metas.return_value = {"original": DriveMeta(doc_type="file", doc_token="original", url=BASE)}
    sub = tmp_path / "sub"
    sub.mkdir()
    first = f"[link](../{NAME}#page=1)"
    code = f"~~~md\n{first}\n~~~\nexample \x60{first}\x60\n"
    md = code + first + ' and [again](<../A %231(2).pdf#page=2> "title")'
    doc = DocxService(client=object())
    doc.convert_markdown = AsyncMock(side_effect=fake_conversion)
    doc.read_revision = AsyncMock(return_value=7)
    plan = await prepare(md, sub, task, links, drive)
    async with write_session(doc, "doc", None, task=task, references=plan):
        result = await doc.convert_markdown_with_images(md, "doc", base_path=sub)
    assert converted_links(result.blocks) == [("link", BASE + "#page=1"), ("again", BASE + "#page=2")]
    assert result.blocks[0]["text"]["elements"][0]["text_run"]["content"].startswith(code)
    drive.matches_file.assert_awaited_once()
    assert drive.matches_file.await_args.kwargs["expected_hash"] == link.local_hash


@pytest.mark.parametrize("out_of_order", [False, True])
async def test_conversion_uses_parent_order_instead_of_block_list_order(tmp_path, out_of_order):
    task, path, _, links, drive = fixture(tmp_path)
    markdown = f"[a]({NAME}#page=1) [b]({NAME}#page=4)"
    plan = await prepare(markdown, tmp_path, task, links, drive)
    service = DocxService(client=object())
    service.read_revision = AsyncMock(return_value=7)

    def convert(text, **kwargs):
        left, right = text.strip().split()
        roots = ["right", "left"] if out_of_order else ["left", "right"]
        return ConvertResult(roots, [text_block("right", right), text_block("left", left)])

    service.convert_markdown = AsyncMock(side_effect=convert)
    async with write_session(service, "doc", None, task=task, references=plan):
        if out_of_order:
            with pytest.raises(RuntimeError, match="顺序"):
                await service.convert_markdown_with_images(markdown, "doc", base_path=tmp_path)
        else:
            converted = await service.convert_markdown_with_images(markdown, "doc", base_path=tmp_path)
            assert converted_links(converted.blocks[::-1]) == [("a", BASE + "#page=1"), ("b", BASE + "#page=4")]


async def test_marker_loss_and_duplicate_abort_before_create(tmp_path):
    task, _, _, links, drive = fixture(tmp_path)
    md = f"[p]({NAME}#page=1)"
    plan = await prepare(md, tmp_path, task, links, drive)
    doc = DocxService(client=object())
    doc.read_revision = AsyncMock(return_value=7)
    for count in (0, 2):
        doc.convert_markdown = AsyncMock(side_effect=lambda t, **kw: fake_conversion(t * count))
        async with write_session(doc, "doc", None, task=task, references=plan):
            with pytest.raises(RuntimeError, match="引用"):
                await doc.convert_markdown_with_images(md, "doc", base_path=tmp_path)


class MemoryDocx:
    """A revisioned mock of list, convert, append, batch_delete. No file endpoints."""

    def __init__(self, fault=None):
        self.fault = fault
        self.revision = 10
        self.rows = [text_block("old", "old")]
        self.actions = []

    async def request_with_retry(self, method, url, **kwargs):
        if method == "GET" and url.endswith("/doc"):
            data = {"document": {"document_id": "doc", "revision_id": self.revision}}
        elif method == "GET" and url.endswith("/blocks"):
            ids = [item["block_id"] for item in self.rows]
            root = {"block_type": 1, "block_id": "doc", "children": ids}
            data = {"items": [root, *self.rows]}
        elif method == "POST" and url.endswith("/convert"):
            data = {"first_level_block_ids": ["b"], "blocks": [text_block("b", kwargs["json"]["content"])]}
        else:
            assert kwargs["params"]["document_revision_id"] == self.revision
            self.actions.append(method)
            self.revision += 1
            data = {"document_revision_id": self.revision}
            if method == "POST" and url.endswith("/children"):
                from copy import deepcopy
                child, = deepcopy(kwargs["json"]["children"])
                child["block_id"] = f"new{self.revision}"
                if self.fault == "strip":
                    child["text"]["elements"][0]["text_run"].pop("text_element_style")
                if self.fault == "reordered":
                    child["text"]["elements"].reverse()
                if self.fault == "unexpected":
                    self.rows.append(text_block("duplicate", "oops"))
                self.rows.insert(kwargs["json"].get("index", len(self.rows)), child)
                data["children"] = [child]
            elif method == "DELETE" and url.endswith("batch_delete"):
                body = kwargs["json"]
                del self.rows[body["start_index"]:body["end_index"]]
            else:
                raise AssertionError("unexpected binary upload or write")
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"code": 0, "data": data})


@pytest.mark.parametrize("fault", [None, "strip", "reordered", "unexpected", "changed"])
async def test_full_replace_checks_new_subtree_before_retiring_old_content(tmp_path, fault):
    task, path, link, links, drive = fixture(tmp_path)
    client = MemoryDocx(fault)
    doc = DocxService(client=client)
    md = f"[A]({NAME}#page=8) [B]({NAME}#page=13)"
    plan = await prepare(md, tmp_path, task, links, drive)
    if fault == "changed":
        drive.matches_file.return_value = False
    async with write_session(doc, "doc", None, task=task, references=plan):
        if fault:
            with pytest.raises(RuntimeError):
                await doc.replace_document_content("doc", md, base_path=tmp_path, update_mode="full")
            assert client.rows[0]["block_id"] == "old"
            assert "DELETE" not in client.actions
        else:
            await doc.replace_document_content("doc", md, base_path=tmp_path, update_mode="full")
            assert client.actions == ["POST", "DELETE"]
            assert converted_links(client.rows) == [("A", BASE + "#page=8"), ("B", BASE + "#page=13")]


async def test_order_and_identity_in_nested_table_are_verified():
    from src.services.docx_references import verified_insertion
    child = text_block("label", "P")
    child["text"]["elements"][0]["text_run"]["text_element_style"] = {"link": {"url": BASE + "#page=4"}}
    blocks = [
        {"block_id": "table", "block_type": 31, "table": {"cells": ["cell"]}},
        {"block_id": "cell", "block_type": 32, "children": ["label"]},
        child,
    ]
    # API order need not be document order. Unreachable blocks are never new receipts.
    from src.services.docx_service import _extract_children_ids
    verified_insertion(blocks, ["table"], list(reversed(blocks)), ["table"], _extract_children_ids)
    with pytest.raises(RuntimeError):
        verified_insertion(blocks, ["table"], [*blocks[:-1], text_block("other", "P")], ["table"], _extract_children_ids)


async def test_link_moved_to_neighbouring_blank_cell_cannot_authorize_replacement():
    from copy import deepcopy
    from src.services.docx_references import verified_insertion
    from src.services.docx_service import _extract_children_ids

    label = text_block("label", "p4")
    run = label["text"]["elements"][0]["text_run"]
    run["text_element_style"] = {"link": {"url": BASE + "#page=4"}}
    planned = [
        {"block_id": "table", "block_type": 31, "table": {"cells": ["c1", "c2"]}},
        {"block_id": "c1", "block_type": 32, "children": ["label"]},
        {"block_id": "c2", "block_type": 32, "children": ["empty"]},
        label, text_block("empty", ""),
    ]
    actual = deepcopy(planned)
    actual[1]["children"], actual[2]["children"] = ["empty"], ["label"]
    with pytest.raises(RuntimeError, match="链接"):
        verified_insertion(planned, ["table"], actual, ["table"], _extract_children_ids)


async def test_repeat_cursor_is_not_an_unbounded_readback():
    client = AsyncMock()
    repeat = {"code": 0, "data": {"items": [], "has_more": True, "page_token": "same"}}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: repeat)
    client.request_with_retry.side_effect = [response, response, AssertionError("third request")]
    with pytest.raises(RuntimeError, match="分页"):
        await DocxService(client=client).list_blocks("doc")
    assert client.request_with_retry.await_count == 2


class TableApi:
    """Emulate a paginated Docx tree with one default paragraph in each new cell."""

    def __init__(self):
        self.revision = 10
        self.root = {"block_id": "doc", "block_type": 1, "children": ["old"]}
        self.table = None
        self.tree = {"doc": self.root, "old": text_block("old", "previous")}
        self.extra_rows = self.pages = self.deletes = 0

    def add_cell(self):
        idx = len(self.table["children"])
        key, blank = f"c{idx}", f"blank{idx}"
        self.table["children"].append(key)
        self.tree[key] = {"block_id": key, "block_type": 32, "children": [blank]}
        self.tree[blank] = text_block(blank, "")

    async def request_with_retry(self, method, url, **kwargs):
        from copy import deepcopy
        import re

        body = kwargs.get("json", {})
        params = kwargs.get("params", {})
        if method == "GET" and url.endswith("/doc"):
            data = {"document": {"document_id": "doc", "revision_id": self.revision}}
        elif method == "GET" and url.endswith("/blocks"):
            start = int(params.get("page_token") or 0)
            end = start + params["page_size"]
            data = {"items": list(self.tree.values())[start:end], "has_more": end < len(self.tree), "page_token": str(end)}
            self.pages += 1
        elif method == "POST" and url.endswith("/convert"):
            markers = re.findall("LSREF[a-f0-9]+N[0-9]+Z", body["content"])
            assert len(markers) == 231
            labels = ["page"] + markers
            cells = [f"source{i}" for i in range(len(labels))]
            blocks = [{"block_type": 31, "block_id": "t", "children": cells,
                       "table": {"property": {"row_size": len(labels), "column_size": 1}}}]
            for key, label in zip(cells, labels):
                blocks.extend([{"block_type": 32, "block_id": key, "children": [key + "p"]}, text_block(key + "p", label)])
            data = {"first_level_block_ids": ["t"], "blocks": list(reversed(blocks))}
        else:
            assert params["document_revision_id"] == self.revision
            self.revision += 1
            data = {"document_revision_id": self.revision}
            key = url.split("/blocks/")[1].split("/")[0]
            parent = self.tree[key]
            if method == "POST" and url.endswith("/children"):
                child, = deepcopy(body["children"])
                name = f"block{self.revision}"
                child["block_id"] = name
                self.tree[name] = child
                parent["children"].insert(body.get("index", len(parent["children"])), name)
                if child["block_type"] == 31:
                    self.table = child
                    child["children"] = []
                    for _ in range(child["table"]["property"]["row_size"]):
                        self.add_cell()
                data["children"] = [child]
            elif method == "PATCH" and "insert_table_row" in body:
                self.table["table"]["property"]["row_size"] += 1
                self.add_cell()
                self.extra_rows += 1
            elif method == "DELETE" and url.endswith("/batch_delete"):
                start, end = body["start_index"], body["end_index"]
                if key == "doc":
                    assert self.pages >= 7
                    assert parent["children"][start:end] == ["old"]
                    self.deletes += 1
                del parent["children"][start:end]
            else:
                raise AssertionError("unexpected upload or write")
        snapshot = deepcopy(data)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"code": 0, "data": snapshot})


async def test_231_page_table_expansion_and_paginated_readback(tmp_path):
    from src.services.docx_service import TABLE_BLOCK_CREATE_MAX_ROWS

    task, _, _, links, drive = fixture(tmp_path)
    md = "| page |\n| --- |\n" + "".join(f"| [p{i}]({NAME}#page={i}) |\n" for i in range(1, 232))
    api = TableApi()
    doc = DocxService(client=api)
    plan = await prepare(md, tmp_path, task, links, drive)
    async with write_session(doc, "doc", None, task=task, references=plan):
        await doc.replace_document_content("doc", md, base_path=tmp_path, update_mode="auto")
    assert api.deletes == 1
    assert api.extra_rows == 232 - TABLE_BLOCK_CREATE_MAX_ROWS
    paragraphs = [api.tree[api.tree[cell]["children"][0]] for cell in api.table["children"]]
    assert converted_links(paragraphs) == [(f"p{i}", BASE + f"#page={i}") for i in range(1, 232)]
    assert drive.matches_file.await_count == 2


async def test_resource_scan_hashes_once_per_path_and_pass(tmp_path, monkeypatch):
    from src.services import sync_runner

    _, path, *_ = fixture(tmp_path)
    calls = []

    def tracked(p):
        calls.append(p)
        return sha256(p.read_bytes()).hexdigest()

    monkeypatch.setattr(sync_runner, "fingerprint", tracked)
    scan = sync_runner.SyncTaskRunner._calculate_local_resource_signature
    text = "".join(f"| [p{i}]({NAME}#page={i}) |\n" for i in range(1, 232))
    first = scan(text, tmp_path)
    assert calls == [path]
    path.write_bytes(b"two")
    assert first != scan(text, tmp_path)
    assert calls == [path, path]


async def test_no_anchor_loss_when_image_syntax_is_used_for_pdf(tmp_path):
    task, _, _, links, drive = fixture(tmp_path)
    md = f"![file]({NAME}#page=3)"
    doc = DocxService(client=object())
    doc.convert_markdown = AsyncMock(side_effect=fake_conversion)
    doc.read_revision = AsyncMock(return_value=7)
    plan = await prepare(md, tmp_path, task, links, drive)
    async with write_session(doc, "doc", None, task=task, references=plan):
        result = await doc.convert_markdown_with_images(md, "doc", base_path=tmp_path)
    assert not result.image_paths and not result.file_paths
    assert converted_links(result.blocks) == [("file", BASE + "#page=3")]


async def test_scoped_link_checker_streams_current_account_bytes(monkeypatch):
    from src.services.drive_service import DriveService
    from src.services.file_downloader import FileDownloader

    client = object()
    calls = []

    async def record(self, token, **kwargs):
        calls.append((self._client, self._base_url, token, kwargs))
        return True

    monkeypatch.setattr(FileDownloader, "matches_file", record)
    drive = DriveService(client, "https://example.invalid")
    assert await drive.matches_file("ref", expected_hash="test", expected_size=3)
    assert calls == [(client, "https://example.invalid", "ref", {"expected_hash": "test", "expected_size": 3})]


async def test_remote_size_change_closes_reference_stream_before_returning():
    from contextlib import asynccontextmanager
    from src.services.drive_service import DriveService

    closed = []

    async def chunks(chunk_size):
        try:
            yield b"changed"
            raise AssertionError("must stop when the original is larger than expected")
        finally:
            closed.append("bytes")

    @asynccontextmanager
    async def stream(method, url):
        try:
            yield SimpleNamespace(status_code=200, aiter_bytes=chunks)
        finally:
            closed.append("response")

    drive = DriveService(SimpleNamespace(stream=stream), "https://example.invalid")
    assert not await drive.matches_file("ref", expected_hash="test", expected_size=3)
    assert closed == ["bytes", "response"]


async def test_single_new_original_before_document_and_retry_after_restart(tmp_path, monkeypatch):
    from src.services.file_uploader import UploadResult
    from src.services.sync_runner import SyncTaskRunner, SyncTaskStatus
    from src.services.sync_upload_orchestration_service import UploadRuntimeServices
    from test_sync_runner_upload_new_doc import FakeBlockService, FakeLinkService

    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    root = tmp_path / "root"
    root.mkdir()
    task, path, _, _, drive = fixture(root)
    task.update_mode = "full"
    note = root / "index.md"
    links = FakeLinkService()
    links.links[str(note)] = SyncLinkItem(
        str(note), "doc", "docx", "t", 1, "folder", local_hash="before", cloud_revision="doc@1|r=10",
    )
    client = MemoryDocx()
    doc = DocxService(client=client)
    drive.list_files.side_effect = lambda *a, **kw: DriveFileList(
        files=[DriveFile(token="original", type="file", name=path.name, url=BASE)]
        if str(path) in links.links else [],
    )
    upload = SimpleNamespace(publish_snapshot=AsyncMock(return_value=UploadResult("original", sha256(b"one").hexdigest())))
    for attempt in range(3):
        note.write_text(f"edition {attempt}\n" + "\n".join(
            f"[p{i}]({NAME}#page={i})" for i in range(1, 232)
        ), encoding="utf-8")
        runner = SyncTaskRunner(link_service=links)
        runner._record_event = lambda status, event, task=None: status.record_event(event)
        runner._block_service = FakeBlockService()
        runner._resolve_cloud_parent = AsyncMock(return_value="folder")
        runner._block_markdown_upload_when_cloud_changed = AsyncMock(return_value=False)
        status = SyncTaskStatus("t")
        await runner._upload_orchestration_service.run_upload_paths(
            task=task, status=status, paths=[note, path],
            runtime=UploadRuntimeServices(doc, upload, drive, None, []), allow_deletes=False,
        )
        assert not status.failed_files, status.last_error
        assert status.completed_files == (2 if attempt == 0 else 1)
        assert links.links[str(note)].local_hash == sha256(note.read_bytes()).hexdigest()
        assert converted_links(client.rows) == [(f"p{i}", BASE + f"#page={i}") for i in range(1, 232)]
    upload.publish_snapshot.assert_awaited_once()
    assert upload.publish_snapshot.await_args.args[0].name == path.name


async def test_same_bytes_need_no_new_drive_version_and_unowned_mirror_is_preserved(tmp_path, monkeypatch):
    from src.services.file_downloader import FileDownloader
    from src.services.file_uploader import FileUploader
    from src.services.transfer_guard import publish_mirror

    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    source = tmp_path / "note.md"
    source.write_bytes(b"same")
    matches = AsyncMock(return_value=True)
    monkeypatch.setattr(FileDownloader, "matches_file", matches)
    api = AsyncMock()
    uploader = FileUploader(client=api)
    result = await uploader.publish_snapshot(
        source, "p", existing_token="known", expected_hash=sha256(b"same").hexdigest(), expected_size=4,
    )
    assert result.file_token == "known"
    api.request_with_retry.assert_not_awaited()
    matches.assert_awaited_once()
    existing = [DriveFile(token="unowned", type="file", name=source.name)]
    with pytest.raises(RuntimeError, match="镜像"):
        await publish_mirror("t", source, uploader, "p", existing)
    api.request_with_retry.assert_not_awaited()


@pytest.mark.parametrize("case", ["same", "different", "shortcut", "renamed", "mixed", "pending", "wrong_parent"])
async def test_unclaimed_mirror_reuse_does_not_establish_ownership(tmp_path, monkeypatch, case):
    from src.services.transfer_guard import CreationGuard, history_dir, publish_mirror

    monkeypatch.setenv("LARKSYNC_DATA_DIR", str(tmp_path / "private"))
    source = tmp_path / "note.md"
    source.write_bytes(b"same")
    entry = DriveFile(name=source.name, token="other", type="file", parent_token="p")
    existing = [entry]
    verify = AsyncMock(return_value=(case != "different"))
    uploader = SimpleNamespace(publish_snapshot=AsyncMock())
    if case == "pending":
        CreationGuard("t", source, "mirror").begin("0" * 64)
    if case == "shortcut":
        entry.type = "shortcut"
    if case == "renamed":
        entry.name = "NOTE.md"
    if case == "mixed":
        existing.append(entry.model_copy(update={"token": "second"}))
    if case == "wrong_parent":
        entry.parent_token = "other"
    if case == "same":
        assert await publish_mirror("t", source, uploader, "p", existing, verify_existing=verify) is False
        verify.assert_awaited_once_with("other", expected_hash=sha256(b"same").hexdigest(), expected_size=4)
    else:
        with pytest.raises(RuntimeError, match="镜像"):
            await publish_mirror("t", source, uploader, "p", existing, verify_existing=verify)
        if case != "different":
            verify.assert_not_awaited()
    uploader.publish_snapshot.assert_not_awaited()
    private = history_dir("t", source)
    assert not (private / ".mirror.json").exists()
    assert (private / ".mirror.pending").exists() == (case == "pending")
