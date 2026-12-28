"""Parse actual UTF-8 output instead of matching link-looking substrings."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from src.services.transcoder import DocxTranscoder
from test_legacy_file_bindings import Docs, isolated_links, node, task  # noqa: F401
from test_legacy_review_regressions import complete_drive
from test_upgrade_review_flow import new_runner, pending_file

pytestmark = pytest.mark.asyncio


import time

from markdown_it import MarkdownIt
from src.services.transfer_guard import fingerprint


@pytest.mark.parametrize(
    "kind", ["normal", "one_page_mismatch", "one_missing_link", "rename_during_review"]
)
async def test_166_repeated_pdf_targets_require_every_page_and_live_identity(tmp_path, links, kind):
    n = 166
    filename = "R (1) #3.pdf"
    root = tmp_path / "w"
    docs = Docs()
    drive = complete_drive([node("id", "A", "docx"), node("asset", filename, "file")])
    cells = ["c" + str(i) for i in range(n + 1)]
    blocks = [
        dict(block_type=1, block_id="id", children=["tb"]),
        dict(
            block_type=31,
            block_id="tb",
            parent_id="id",
            children=cells,
            table={"cells": cells, "property": {"column_size": 1, "row_size": len(cells)}},
        ),
    ]
    lines = ["| PDF |", "| --- |"]
    for i, cell in enumerate(cells):
        content = "P" + str(i) if i else "PDF"
        run = {"content": content}
        if i:
            page = i + 1 if kind == "one_page_mismatch" and i == 101 else i
            if not (kind == "one_missing_link" and i == 100):
                run.update(
                    text_element_style={
                        "link": {"url": f"https://team.feishu.cn/file/asset#page={page}"}
                    }
                )
            lines.append(f"| [P{i}](R%20%281%29%20%233.pdf#page={i}) |")
        blocks.extend(
            [
                dict(block_type=32, block_id=cell, parent_id="tb", children=["b" + cell]),
                dict(
                    block_type=2,
                    block_id="b" + cell,
                    parent_id=cell,
                    text={"elements": [{"text_run": run}]},
                ),
            ]
        )
    docs.list_blocks = AsyncMock(return_value=blocks)
    path = await pending_file(links, root, ("\n".join(lines) + "\n").encode("utf8"))
    target = root / filename
    target.write_bytes(b"test")
    await links.upsert_link(
        str(target),
        "asset",
        "file",
        "task",
        local_hash=fingerprint(target),
        local_size=4,
        local_mtime=target.stat().st_mtime,
        cloud_parent_token="root",
        cloud_name=filename,
        cloud_mtime=1700000000,
    )
    if kind == "rename_during_review":

        async def rev(*a):
            if docs.read_revision.await_count == 2:
                drive.list_files.return_value.files[1].name = "new.pdf"
            return 11

        docs.read_revision = AsyncMock(side_effect=rev)
    renderer = DocxTranscoder()
    t = task(root, sync_mode="bidirectional", last_run_at=time.time(), delete_policy="off")
    try:
        digest = fingerprint(path)
        runner = new_runner(links, drive, docs=docs, projector=renderer)
        await runner.run_scheduled_upload(t)
        record = await links.get_by_local_path(str(path))
        assert fingerprint(path) == digest
        assert record.review_pending == (kind != "normal")
        if kind == "normal":
            docs.read_revision = AsyncMock(return_value=12)
            blocks[-1]["text"]["elements"][0]["text_run"]["content"] = "changed"
            newdrive = complete_drive(
                [node("id", "A", "docx", 1700001222), node("asset", filename, "file")]
            )
            r2 = new_runner(links, newdrive, docs=docs, projector=renderer)
            await r2.run_scheduled_download(t)
            text = path.read_text()
            assert "changed" in text
            md = MarkdownIt("commonmark").enable("table")
            hrefs = [
                q.attrGet("href")
                for b in md.parse(text)
                for q in b.children or []
                if q.type == "link_open"
            ]
            assert hrefs == [f"R%20%281%29%20%233.pdf#page={i + 1}" for i in range(n)]
    finally:
        await renderer.close()


@pytest.mark.parametrize(
    "which", ["normal", "close_bracket", "pipe", "space_in_url", "paren", "multiline"]
)
async def test_markdown_link_can_be_parsed_inside_a_table(tmp_path, links, which):
    root = tmp_path / "w"
    docs = Docs()
    drive = complete_drive([node("id", "A", "docx")])
    docs.list_blocks = AsyncMock(
        return_value=[
            dict(block_type=1, block_id="id", children=["b"]),
            dict(
                block_type=2,
                block_id="b",
                parent_id="id",
                text={"elements": [{"text_run": {"content": "previous"}}]},
            ),
        ]
    )
    path = await pending_file(links, root, b"previous\n")
    renderer = DocxTranscoder()
    t = task(root, sync_mode="bidirectional", last_run_at=time.time(), delete_policy="off")
    try:
        runner = new_runner(links, drive, docs=docs, projector=renderer)
        await runner.run_scheduled_upload(t)
        assert not (await links.get_by_local_path(str(path))).review_pending
        label = {"close_bracket": "Q] 2026", "pipe": "Q | 2026", "multiline": "Q\n2026"}.get(which, "Q")
        url = (
            "https://example.invalid/"
            + {"space_in_url": "my report", "paren": "foo)bar"}.get(which, "report")
            + ".pdf#page=17"
        )
        docs.read_revision = AsyncMock(return_value=12)
        docs.list_blocks = AsyncMock(
            return_value=[
                dict(block_type=1, block_id="id", children=["table"]),
                dict(
                    block_type=31,
                    block_id="table",
                    parent_id="id",
                    children=["c1", "c2"],
                    table={"cells": ["c1", "c2"], "property": {"column_size": 1, "row_size": 2}},
                ),
                dict(block_type=32, block_id="c1", parent_id="table", children=["title"]),
                dict(
                    block_type=2,
                    block_id="title",
                    parent_id="c1",
                    text={"elements": [{"text_run": {"content": "PDF"}}]},
                ),
                dict(block_type=32, block_id="c2", parent_id="table", children=["b"]),
                dict(
                    block_type=2,
                    block_id="b",
                    parent_id="c2",
                    text={
                        "elements": [
                            {
                                "text_run": {
                                    "content": label,
                                    "text_element_style": {"link": {"url": url}},
                                }
                            }
                        ]
                    },
                ),
            ]
        )
        r2 = new_runner(
            links, complete_drive([node("id", "A", "docx", 1700001222)]), docs=docs, projector=renderer
        )
        await r2.run_scheduled_download(t)
        source = path.read_text()
        events = [e.status for e in r2.get_status(t.id).last_files]

        def parse(md):
            return [
                token.attrGet("href")
                for block in md.parse(source)
                for token in (block.children or [])
                if token.type == "link_open"
            ]

        raw = parse(MarkdownIt("commonmark"))
        table = parse(MarkdownIt("commonmark").enable("table"))
        assert "downloaded" in events
        assert len(raw) == len(table) == 1
        assert raw == table and table[0].endswith("#page=17")
        if which == "paren":
            assert "foo%29bar" in table[0]
        if which == "space_in_url":
            assert "my%20report" in table[0]
    finally:
        await renderer.close()
