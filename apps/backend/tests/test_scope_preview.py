from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api.sync_scope_preview import ScopePreviewRequest, preview_scope
from src.services.sync_scope import SyncScope
from src.services.sync_scope_preview import iter_local_targets, scan_scope


def task_at(tmp_path, **rules):
    return SimpleNamespace(local_path=str(tmp_path), sync_mode="bidirectional", md_sync_mode="native",
                           ignored_subpaths=[], path_sync_rules=[], default_max_upload_mib=1,
                           sync_scope=SyncScope(**rules))


def test_scan_totals_duplicates_and_protected_bindings(tmp_path):
    latest = tmp_path / "latest"
    latest.mkdir()
    doc = latest / "read.md"
    doc.write_text("[a](../old.pdf#page=1) [b](../old.pdf#page=2) [c](good.pdf) "
                   "[d](huge.pdf) [web](https://example.org) \x60[code](no.pdf)\x60", encoding="utf8")
    (tmp_path/"old.pdf").touch()
    (latest/"good.pdf").write_bytes(b"yes")
    (latest/"huge.pdf").write_bytes(b"x" * (2**20 + 10))
    task = task_at(tmp_path, mode="selected", included=[{"path":"latest","kind":"folder"}])
    bound = {doc: 20, tmp_path/"old.pdf": 100, tmp_path/"missing.pdf": 123, latest/"huge.pdf":20}
    result = scan_scope(task, bound)
    assert (result.scanned_count, result.eligible_count, result.excluded_count) == (4, 2, 1)
    assert (result.bound_count, result.leaving_count, result.oversized_count) == (1, 3, 1)
    assert result.eligible_bytes == doc.stat().st_size + 3
    assert result.reference_count == 4 and result.unavailable_reference_count == 3
    assert {i.path for i in result.items if i.reason == "unavailable_reference"} == {"old.pdf", "latest/huge.pdf"}
    assert not any(str(tmp_path) in i.path for i in result.items)
    assert (tmp_path/"old.pdf").is_file() and len(bound) == 4


def test_references_decode_unicode_and_keep_local_images(tmp_path):
    assert list(iter_local_targets(tmp_path/"doc.md", "![a](<a%20b.png>) [p](x(y).pdf#page=1) [s](#intro)")) == [
        tmp_path/"a b.png",tmp_path/"x(y).pdf"]


def test_truncation_limits_only_examples_and_hides_external_names(tmp_path):
    for index in range(130):
        (tmp_path / f"{index}.txt").touch()
    (tmp_path / "read.md").write_text("[d](../outside/hidden.txt)", encoding="utf8")
    result = scan_scope(task_at(tmp_path), {})
    assert result.truncated and result.eligible_count == 131
    assert result.unavailable_reference_count == 1
    assert "hidden" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_preview_account_and_directory_must_match(tmp_path, monkeypatch):
    payload = ScopePreviewRequest(task_id="other", local_path=str(tmp_path), sync_scope=SyncScope())
    service = AsyncMock()
    monkeypatch.setattr("src.api.sync_scope_preview.SyncTaskService", lambda: service)
    for item, status in [(None,404), (task_at(tmp_path.parent),400)]:
        service.get_task.return_value = item
        with pytest.raises(HTTPException) as error:
            await preview_scope(payload)
        assert error.value.status_code == status


@pytest.mark.asyncio
async def test_new_task_preview_is_read_only(tmp_path):
    (tmp_path/"a.md").touch()
    payload = ScopePreviewRequest(local_path=str(tmp_path), sync_scope=SyncScope(), default_max_upload_mib=8)
    out = await preview_scope(payload)
    assert out.data.max_upload_mib == 8 and out.data.eligible_count == 1
    assert list(tmp_path.iterdir()) == [tmp_path/"a.md"]


@pytest.mark.asyncio
async def test_manual_markdown_cannot_bypass_selection_with_base_path(tmp_path, monkeypatch):
    from src.api import sync_tasks
    path = tmp_path / "process.md"
    path.write_text("synthetic", encoding="utf8")
    task = task_at(tmp_path, mode="selected")
    monkeypatch.setattr(sync_tasks.service, "get_task", AsyncMock(return_value=task))
    monkeypatch.setattr(sync_tasks, "DocxService", lambda: pytest.fail("unexpected cloud request"))
    with pytest.raises(HTTPException) as error:
        await sync_tasks.replace_markdown(sync_tasks.MarkdownReplaceRequest(
            task_id="test", document_id="sample", markdown_path=str(path), base_path=str(tmp_path),
        ))
    assert error.value.status_code == 403
