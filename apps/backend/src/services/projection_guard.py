"""Only complete, uniquely reachable document content may establish an upgrade baseline."""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from src.services import docx_parser as block
from src.services.drive_service import DriveService
from src.services.file_workspace import (
    FileWorkspace,
    IdentityChanged,
    WorkspaceError,
    checked_path,
)
from src.services.sync_link_service import SyncLinkService
from src.services.sync_task_service import SyncTaskItem
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import fingerprint


class PartialProjection(WorkspaceError):
    """A valid online object represented by a preview, not by the complete content."""


_TEXT = {
    block.BLOCK_TYPE_TEXT,
    block.BLOCK_TYPE_CODE,
    block.BLOCK_TYPE_QUOTE,
    *block.LIST_BLOCK_TYPES,
    *range(block.BLOCK_TYPE_HEADING_MIN, block.BLOCK_TYPE_HEADING_MAX + 1),
}
_SUPPORTED = {
    *_TEXT,
    block.BLOCK_TYPE_TABLE,
    block.BLOCK_TYPE_TABLE_CELL,
    block.BLOCK_TYPE_PAGE,
    block.BLOCK_TYPE_FILE,
    block.BLOCK_TYPE_IMAGE,
    block.BLOCK_TYPE_DIVIDER,
    block.BLOCK_TYPE_GRID,
    block.BLOCK_TYPE_GRID_COLUMN,
    block.BLOCK_TYPE_CALLOUT,
    block.BLOCK_TYPE_QUOTE_CONTAINER,
}
_LEAF = {
    block.BLOCK_TYPE_FILE,
    block.BLOCK_TYPE_IMAGE,
    block.BLOCK_TYPE_DIVIDER,
    block.BLOCK_TYPE_CODE,
    block.BLOCK_TYPE_SHEET,
    block.BLOCK_TYPE_ADD_ONS,
}


def _table_cells(item: dict, children: list[str]) -> list[str]:
    table = item.get("table") or {}
    raw = table.get("cells") or []
    cells = DocxTranscoder._flatten_table_cells(raw) if raw else children
    prop = table.get("property") or {}
    rows, columns = prop.get("row_size"), prop.get("column_size")
    if (
        type(rows) is not int
        or type(columns) is not int
        or min(rows, columns) < 1
        or len(cells) != rows * columns
        or (children and cells != children)
    ):
        raise WorkspaceError("表格行列与实际单元格不一致，无法完整核对")
    return cells


def _text_warning(parser: block.DocxParser, item: dict) -> str | None:
    container = parser._resolve_text_block(item)
    if not container and item["block_type"] in _TEXT:
        raise WorkspaceError("文档缺少正文块内容，未确认映射")
    if not container:
        return None
    for element in container.get("elements") or []:
        if not isinstance(element, dict) or len(element) != 1:
            return "正文元素无法完整表示"
        if "text_run" in element:
            text = element["text_run"].get("content")
            if not isinstance(text, str):
                raise WorkspaceError("正文内容缺失，未确认映射")
            if not text and (element["text_run"].get("text_element_style") or {}).get("link"):
                return "存在没有可见文字的链接"
            if any(
                c in text
                for c in ("\r", "\u2028", "\u2029", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\0")
            ):
                return "正文含转换时会被替换的控制字符"
        elif not {"line_break", "linebreak", "hard_break"}.intersection(element):
            # A mention, reminder or equation can render as plain text without
            # carrying its target, date, attributes or identity.
            return "正文包含无法完整核对的特殊元素"
    return None


def assess_projection(blocks: list[dict]) -> str | None:
    """Malformed responses fail. Limited projections can only be exported for comparison."""
    if not blocks:
        # The renderer also rejects an empty document.
        return None
    by_id = {item.get("block_id"): item for item in blocks}
    pages = [key for key, item in by_id.items() if item.get("block_type") == block.BLOCK_TYPE_PAGE]
    if not all(isinstance(k, str) and k for k in by_id) or len(by_id) != len(blocks) or len(pages) != 1:
        raise WorkspaceError("云端文档缺少唯一根节点或存在重复的内容块")
    parser = block.DocxParser(blocks)
    seen: set[str] = set()
    pending = [(pages[0], None, 0)]
    warning = None
    while pending:
        key, parent, depth = pending.pop()
        item = by_id.get(key)
        if not item or key in seen or depth > 120:
            raise WorkspaceError("文档包含缺失、重复或过深的内容块，未确认映射")
        seen.add(key)
        if item.get("parent_id") and item["parent_id"] != parent:
            raise WorkspaceError("文档内容块的父子关系不一致")
        kind = item.get("block_type")
        children = item.get("children") or []
        if not isinstance(children, list) or any(not isinstance(key, str) for key in children):
            raise WorkspaceError("文档子块清单不完整")
        if kind == block.BLOCK_TYPE_TABLE:
            children = _table_cells(item, children)
            if any(
                by_id.get(cell, {}).get("block_type") != block.BLOCK_TYPE_TABLE_CELL for cell in children
            ):
                raise WorkspaceError("表格中有无法读取的单元格")
            if (item.get("table") or {}).get("merge_info") and any(
                part.get("row_span", 1) > 1 or part.get("col_span", 1) > 1
                for part in item["table"]["merge_info"]
            ):
                warning = "合并单元格无法在 Markdown 中完整表示"
        elif kind == block.BLOCK_TYPE_TABLE_CELL:
            if by_id.get(parent, {}).get("block_type") != block.BLOCK_TYPE_TABLE:
                raise WorkspaceError("单元格没有对应的表格")
        elif kind == block.BLOCK_TYPE_SHEET:
            warning = "内嵌电子表格仅有预览，无法验证完整表格与版本"
        elif kind not in _SUPPORTED:
            warning = "文档包含插件或暂不支持完整核对的内容块"
        elif kind in _TEXT or kind in {block.BLOCK_TYPE_CALLOUT, block.BLOCK_TYPE_QUOTE_CONTAINER}:
            warning = _text_warning(parser, item) or warning
            content = parser.text_from_block(item, strip=False)
            if (
                content.endswith("\n")
                or (not content and kind == block.BLOCK_TYPE_TEXT)
                or (not content and block.BLOCK_TYPE_HEADING_MIN <= kind <= block.BLOCK_TYPE_HEADING_MAX)
            ):
                warning = "正文中存在转换时可能合并的空行"
        if kind in _LEAF and children:
            raise WorkspaceError("无法保证该内容块下的全部材料已被转换")
        pending.extend((child, key, depth + 1) for child in children)
    if len(seen) != len(by_id):
        raise WorkspaceError("存在未被引用的云端内容块，无法确认正文和资源完整")
    return warning


def direct_urls(blocks: list[dict]) -> set[tuple[str, str]]:
    targets: set[tuple[str, str]] = set()
    stack: list[object] = list(blocks)
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            url = value.get("url")
            if isinstance(url, str) and (parsed := block.direct_link(block.decode_link(url))):
                targets.add((parsed[0], parsed[1]))
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return targets


async def confirmed_urls(
    ws: FileWorkspace,
    drive: DriveService | None,
    targets: set[tuple[str, str]],
    links: Mapping[str, Path],
) -> dict[tuple[str, str], str]:
    """Resolve only actual URLs. Never turn an obsolete target into a matching local link."""
    allowed = {}
    if not drive:
        return allowed
    for kind, token in targets:
        path = links.get(token)
        if path is None or not path.is_file():
            continue
        link = await ws.links.get_by_local_path(str(path))
        if not link or link.cloud_token != token or link.cloud_type != kind or link.via_shortcut:
            continue
        row = ws.row(link)
        if not row or link.protected_binding:
            continue
        try:
            bound = await ws.resolve(row.path, row.binding)
            await ws.member(drive, bound)
        except IdentityChanged:
            continue
        if bound.path.is_file():
            allowed[(kind, token)] = row.binding
    return allowed


class DownloadReferences(dict[str, Path]):
    """Expose only current, verified destinations to one automatic conversion.

    An unbound URL stays a URL. An unbound inline file must be downloaded into
    its own attachments directory, never borrowed from a previous sync.
    """

    def __init__(
        self, task: SyncTaskItem, links: SyncLinkService, drive: DriveService, index: Mapping[str, Path]
    ):
        super().__init__()
        self.task = task
        self.links = links
        self.drive = drive
        self.index = index
        self.allowed: dict[tuple[str, str], str] = {}

    def permits_url(self, kind: str, token: str) -> bool:
        return (kind, token) in self.allowed

    async def _assets(
        self,
        ws: FileWorkspace,
        blocks: list[dict],
        renderer: DocxTranscoder,
    ) -> dict[str, tuple[str, str]]:
        with tempfile.TemporaryDirectory(prefix="larksync-assets-") as name:
            scratch = Path(name)
            with ws.project_resources(scratch, ws.root, inspect_only=True):
                files = await renderer.check_mapped_attachments(blocks, self, ws.root, scratch)
        for rel, (_, digest) in files.items():
            if await asyncio.to_thread(fingerprint, checked_path(ws.root, rel)) != digest:
                raise PartialProjection("关联附件和当前云端内容不一致")
        return files

    @asynccontextmanager
    async def verified(self, blocks: list[dict], renderer: DocxTranscoder) -> AsyncIterator[None]:
        embedded = {
            ("file", token)
            for item in blocks
            if item.get("block_type") == block.BLOCK_TYPE_FILE
            if (token := DocxTranscoder._extract_file_info(item)[0])
        }
        targets = direct_urls(blocks) | embedded
        if not targets or not self.index:
            yield
            return
        ws = FileWorkspace(self.task, self.links)
        allowed = await confirmed_urls(ws, self.drive, targets, self.index)
        self.allowed = {key: value for key, value in allowed.items() if self.index[key[1]].is_file()}
        for _, token in self.allowed:
            self[token] = self.index[token]
        mapped = bool(embedded.intersection(self.allowed))
        try:
            initial = await self._assets(ws, blocks, renderer) if mapped else {}
            yield
            if (
                self.allowed
                and await confirmed_urls(ws, self.drive, set(self.allowed), self.index) != self.allowed
            ):
                raise PartialProjection("转换时引用对象的身份或位置发生变化")
            if any(not path.is_file() for path in self.values()):
                raise PartialProjection("转换时本地引用目标已消失")
            if mapped and await self._assets(ws, blocks, renderer) != initial:
                raise PartialProjection("转换时关联附件发生变化")
        except IdentityChanged as exc:
            raise PartialProjection(str(exc)) from exc
