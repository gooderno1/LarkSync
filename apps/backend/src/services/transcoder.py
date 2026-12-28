from __future__ import annotations

import asyncio

import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from uuid import uuid4

from src.services.transfer_guard import fingerprint, install_download, stage_download


from src.core.paths import data_dir
from src.services.docx_parser import (
    BLOCK_TYPE_ADD_ONS,
    BLOCK_TYPE_CALLOUT,
    BLOCK_TYPE_CODE,
    BLOCK_TYPE_DIVIDER,
    BLOCK_TYPE_FILE,
    BLOCK_TYPE_GRID,
    BLOCK_TYPE_GRID_COLUMN,
    BLOCK_TYPE_HEADING_MAX,
    BLOCK_TYPE_HEADING_MIN,
    BLOCK_TYPE_IMAGE,
    BLOCK_TYPE_ORDERED,
    BLOCK_TYPE_PAGE,
    BLOCK_TYPE_QUOTE,
    BLOCK_TYPE_QUOTE_CONTAINER,
    BLOCK_TYPE_SHEET,
    BLOCK_TYPE_TABLE,
    BLOCK_TYPE_TABLE_CELL,
    BLOCK_TYPE_TEXT,
    BLOCK_TYPE_TODO,
    DocxParser,
    direct_link,
    markdown_href,
    LIST_BLOCK_TYPES,
    _normalize_table_cell_text,
    _resolve_ordered_index,
)
from src.services.feishu_client import FeishuClient
from src.services.file_downloader import FileDownloader
from src.services.path_sanitizer import sanitize_filename
from src.services.sheet_service import SheetService
from src.services.transcoder_sheet_helper import TranscoderSheetHelper
from src.services.account_runtime import current_open_base_url


@dataclass(frozen=True)
class _Resource:
    token: str
    path: Path
    relative: Path
    marker: str = field(default_factory=lambda: uuid4().hex)


def _md_path(path: Path) -> str:
    return (path.as_posix().replace("%", "%25").replace(" ", "%20")
            .replace("(", "%28").replace(")", "%29").replace("#", "%23").replace("?", "%3F"))


def _default_assets_root() -> Path:
    return data_dir() / "assets"


class MediaDownloader:
    def __init__(
        self, client: FeishuClient | None = None, base_url: str | None = None
    ) -> None:
        self._client = client or FeishuClient()
        self._base_url = (base_url or current_open_base_url()).rstrip("/")

    async def download(self, file_token: str, output_path: Path) -> None:
        url = f"{self._base_url}/open-apis/drive/v1/medias/{file_token}/download"
        response = await self._client.request("GET", url)
        response.raise_for_status()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(response.content)

    async def close(self) -> None:
        await self._client.close()


class _Separator(str):
    """Layout spacing inserted by the renderer, distinct from an authored blank line."""


class _LineBuffer:
    def __init__(self, blank_line: str = "") -> None:
        self.lines: list[str] = []
        self._blank_line = blank_line

    def add_block(self, block_lines: list[str]) -> None:
        if not block_lines:
            return
        if self.lines and self.lines[-1] != self._blank_line:
            self.lines.append(_Separator(self._blank_line))
        self.lines.extend(block_lines)


class DocxTranscoder:
    def __init__(
        self,
        assets_root: Path | None = None,
        downloader: MediaDownloader | None = None,
        file_downloader: FileDownloader | None = None,
        sheet_service: SheetService | None = None,
        attachments_dir_name: str = "attachments",
    ) -> None:
        self._assets_root = assets_root or _default_assets_root()
        self._assets_relative = Path("assets")
        self._downloader = downloader or MediaDownloader()
        self._file_downloader = file_downloader or FileDownloader()
        self._sheet_service = sheet_service
        self._sheet_helper = TranscoderSheetHelper(sheet_service)
        self._attachments_dir_name = attachments_dir_name

    async def to_markdown(
        self,
        document_id: str,
        blocks: list[dict],
        *,
        base_dir: Path | None = None,
        link_map: Mapping[str, Path] | None = None,
    ) -> str:
        resolved_base = Path(base_dir) if base_dir is not None else None
        resolved_link_map = link_map or {}
        link_rewriter = self._build_link_rewriter(resolved_base, resolved_link_map)

        known = {block.get("block_id") for block in blocks}
        if any(child not in known for block in blocks for child in block.get("children") or []):
            raise RuntimeError("云文档缺少引用的子块，拒绝保存不完整的正文")
        parser = DocxParser(blocks, link_rewriter=link_rewriter)
        ordered_ids = parser.resolve_order()
        sheet_tables = await self._sheet_helper.prepare_sheet_tables(blocks)
        images: list[_Resource] = []
        attachments: list[_Resource] = []
        lines = self._render_block_ids(
            ordered_ids,
            parser,
            document_id,
            images,
            attachments,
            base_dir=resolved_base,
            link_map=resolved_link_map,
            base_indent="",
            quote_prefix="",
            sheet_tables=sheet_tables,
        )

        # Traversal of a valid source tree does not prove the renderer consumed it.
        # Fail before fetching resources if a rendering branch dropped a subtree.
        missing = {b["block_id"] for b in blocks if b.get("block_id")
                   and b.get("block_type") != BLOCK_TYPE_PAGE} - parser.rendered
        if missing:
            raise RuntimeError("转换未覆盖全部正文与资源，保留原文")
        markdown = "\n".join(lines)
        destinations: dict[str, str] = {}
        for items, is_image in ((images, True), (attachments, False)):
            for resource in items:
                if resource.marker not in markdown:
                    raise RuntimeError("文档附件或图片未生成有效引用")
                local = await self._save_resource(resource, resolved_base, is_image)
                resolved = markdown_href(_md_path(resource.relative.with_name(local.name)))
                destinations[resource.marker] = resolved
                markdown = markdown.replace(resource.marker, resolved)
        expected = [(kind, destinations.get(url, url)) for kind, url in parser.rendered_links]
        resolve_urls = getattr(resolved_link_map, "resolve_urls", None)
        if resolve_urls:
            markdown, expected = resolve_urls(markdown, expected)
        if expected:
            from src.services.markdown_references import complete_rendered_links
            from src.services.projection_guard import PartialProjection

            if not await asyncio.to_thread(complete_rendered_links, markdown, expected):
                raise PartialProjection("生成的 Markdown 无法完整解析原始链接和页码")
        return markdown

    async def check_mapped_attachments(
        self, blocks: list[dict], link_map: Mapping[str, Path], root: Path, scratch: Path,
    ) -> dict[str, tuple[str, str]]:
        """An existing link changes rendering, never the need to verify file bytes."""
        from src.services.file_workspace import IdentityChanged, checked_path
        from src.services.sync_path_mode import allows_resource_download

        result: dict[str, tuple[str, str]] = {}
        for block in blocks:
            if block.get("block_type") != BLOCK_TYPE_FILE:
                continue
            token, _ = self._extract_file_info(block)
            if not token or token not in link_map:
                continue
            path = link_map[token]
            if not path.is_relative_to(root):
                raise IdentityChanged("附件不属于当前任务，保留原映射")
            rel = path.relative_to(root).as_posix()
            checked_path(root, rel)
            if rel in result:
                if result[rel][0] != token:
                    raise IdentityChanged("多个不同附件指向相同路径，暂不确认")
                continue
            target = scratch / rel
            if not allows_resource_download(target):
                raise IdentityChanged("关联附件受路径规则保护，暂不确认")
            downloaded = await self._save_resource(_Resource(token, target, Path(rel)), scratch, False)
            digest = await asyncio.to_thread(fingerprint, downloaded)
            if not digest:
                raise RuntimeError("无法核对关联附件内容")
            result[rel] = (token, digest)
        return result

    async def _save_resource(self, resource: _Resource, base: Path | None, is_image: bool) -> Path:
        target = resource.path
        from src.services.sync_path_mode import allows_resource_download
        if not allows_resource_download(target):
            raise RuntimeError("附件目录受同步规则保护，已停止下载")
        if not target.resolve().is_relative_to((base or self._assets_root).resolve()):
            raise RuntimeError("附件目标在文档目录之外")
        with stage_download(target) as stage:
            async def media() -> None:
                await self._downloader.download(resource.token, stage)

            async def file() -> None:
                await self._file_downloader.download(
                    file_token=resource.token, file_name=stage.name,
                    target_dir=stage.parent, mtime=time.time(),
                )

            primary, fallback = (media, file) if is_image else (file, media)
            try:
                await primary()
            except Exception:
                stage.unlink(missing_ok=True)
                try:
                    await fallback()
                except Exception as exc:
                    raise RuntimeError("文档附件或图片下载失败，未确认正文") from exc
            digest = fingerprint(stage)
            if not digest or not stage.stat().st_size:
                raise RuntimeError("文档附件或图片下载内容为空")
            current = fingerprint(target)
            if current and current != digest:
                target = target.with_name(f"{target.stem[:100]}-{digest[:16]}{target.suffix}")
                if not allows_resource_download(target):
                    raise RuntimeError("同名资源的备用路径受同步规则保护")
                current = fingerprint(target)
            if current != digest:
                install_download("asset", target, stage, None, baseline=None)
            return target

    def _render_block_ids(
        self,
        block_ids: list[str],
        parser: DocxParser,
        document_id: str,
        images: list[_Resource],
        attachments: list[_Resource],
        *,
        base_dir: Path | None,
        link_map: Mapping[str, Path],
        base_indent: str,
        quote_prefix: str,
        sheet_tables: dict[str, list[str]],
    ) -> list[str]:
        blank_line = quote_prefix.rstrip() if quote_prefix else ""
        buffer = _LineBuffer(blank_line=blank_line)
        index = 0
        while index < len(block_ids):
            block_id = block_ids[index]
            block = parser.get_block(block_id)
            if not block:
                index += 1
                continue
            block_type = block.get("block_type")
            if block_type in LIST_BLOCK_TYPES:
                group_ids = [block_id]
                list_type = block_type
                index += 1
                while index < len(block_ids):
                    next_block = parser.get_block(block_ids[index])
                    if next_block and next_block.get("block_type") == list_type:
                        group_ids.append(block_ids[index])
                        index += 1
                    else:
                        break
                lines = self._render_list_group(
                    group_ids,
                    list_type,
                    parser,
                    document_id,
                    images,
                    attachments,
                    base_dir=base_dir,
                    link_map=link_map,
                    base_indent=base_indent,
                    quote_prefix=quote_prefix,
                    sheet_tables=sheet_tables,
                )
                buffer.add_block(lines)
                continue

            parser.rendered.add(block_id)
            lines = self._render_block(
                block,
                parser,
                document_id,
                images,
                attachments,
                base_dir=base_dir,
                link_map=link_map,
                base_indent=base_indent,
                quote_prefix=quote_prefix,
                sheet_tables=sheet_tables,
            )
            buffer.add_block(lines)
            index += 1

        return buffer.lines

    def _render_list_group(
        self,
        block_ids: list[str],
        list_type: int,
        parser: DocxParser,
        document_id: str,
        images: list[_Resource],
        attachments: list[_Resource],
        *,
        base_dir: Path | None,
        link_map: Mapping[str, Path],
        base_indent: str,
        quote_prefix: str,
        sheet_tables: dict[str, list[str]],
    ) -> list[str]:
        marker = "- "
        if list_type == BLOCK_TYPE_ORDERED:
            marker = ""
        elif list_type == BLOCK_TYPE_TODO:
            marker = "- [ ] "

        prefix = f"{quote_prefix}{base_indent}"
        keep_blank = bool(quote_prefix)
        lines: list[str] = []
        ordered_index: int | None = None
        for block_id in block_ids:
            block = parser.get_block(block_id)
            if not block:
                continue
            text = parser.text_from_block(block, strip=False)
            parser.rendered.add(block_id)
            effective_marker = marker
            if list_type == BLOCK_TYPE_TODO:
                todo = block.get("todo") or {}
                style = todo.get("style") or {}
                if style.get("done"):
                    effective_marker = "- [x] "
            elif list_type == BLOCK_TYPE_ORDERED:
                ordered = block.get("ordered") or {}
                style = ordered.get("style") or {}
                sequence = style.get("sequence")
                ordered_index = _resolve_ordered_index(ordered_index, sequence)
                effective_marker = f"{ordered_index}. "
            text_lines = self._split_multiline_text(text)
            first_line = f"{effective_marker}{text_lines[0]}" if text_lines[0] else effective_marker.rstrip()
            lines.append(self._line_with_prefix(prefix, first_line, keep_blank=keep_blank))
            continuation_prefix = f"{prefix}{' ' * len(effective_marker)}"
            for continuation in text_lines[1:]:
                lines.append(
                    self._line_with_prefix(
                        continuation_prefix, continuation, keep_blank=keep_blank
                    )
                )
            children = parser.children_ids(block_id)
            if children:
                indent_step = "   " if list_type == BLOCK_TYPE_ORDERED else "  "
                child_lines = self._render_block_ids(
                    children,
                    parser,
                    document_id,
                    images,
                    attachments,
                    base_dir=base_dir,
                    link_map=link_map,
                    base_indent=f"{base_indent}{indent_step}",
                    quote_prefix=quote_prefix,
                    sheet_tables=sheet_tables,
                )
                lines.extend(child_lines)
        return lines

    def _render_block(
        self,
        block: dict,
        parser: DocxParser,
        document_id: str,
        images: list[_Resource],
        attachments: list[_Resource],
        *,
        base_dir: Path | None,
        link_map: Mapping[str, Path],
        base_indent: str,
        quote_prefix: str,
        sheet_tables: dict[str, list[str]],
    ) -> list[str]:
        block_type = block.get("block_type")
        prefix = f"{quote_prefix}{base_indent}"
        keep_blank = bool(quote_prefix)

        if block_type == BLOCK_TYPE_PAGE:
            children = parser.children_ids(block.get("block_id", ""))
            if children:
                return self._render_block_ids(
                    children,
                    parser,
                    document_id,
                    images,
                    attachments,
                    base_dir=base_dir,
                    link_map=link_map,
                    base_indent=base_indent,
                    quote_prefix=quote_prefix,
                    sheet_tables=sheet_tables,
                )
            return []

        if block_type == BLOCK_TYPE_TABLE_CELL:
            return []

        if BLOCK_TYPE_HEADING_MIN <= (block_type or 0) <= BLOCK_TYPE_HEADING_MAX:
            level = block_type - 2
            text = parser.text_from_block(block, strip=False)
            line = f"{'#' * level} {text}"
            lines = [self._line_with_prefix(prefix, line, keep_blank=keep_blank)] if text else []
            children = parser.children_ids(block.get("block_id", ""))
            if children:
                child_lines = self._render_block_ids(
                    children,
                    parser,
                    document_id,
                    images,
                    attachments,
                    base_dir=base_dir,
                    link_map=link_map,
                    base_indent=base_indent,
                    quote_prefix=quote_prefix,
                    sheet_tables=sheet_tables,
                )
                if lines and child_lines and lines[-1] != "":
                    lines.append(_Separator(""))
                lines.extend(child_lines)
            return lines

        if block_type == BLOCK_TYPE_TEXT:
            text = parser.text_from_block(block, strip=False)
            lines: list[str] = []
            if text:
                lines.extend(
                    self._prefix_lines(
                        prefix,
                        self._split_multiline_text(text),
                        keep_blank=keep_blank,
                    )
                )
            children = parser.children_ids(block.get("block_id", ""))
            if children:
                child_lines = self._render_block_ids(
                    children,
                    parser,
                    document_id,
                    images,
                    attachments,
                    base_dir=base_dir,
                    link_map=link_map,
                    base_indent=base_indent,
                    quote_prefix=quote_prefix,
                    sheet_tables=sheet_tables,
                )
                if lines and child_lines and lines[-1] != "":
                    lines.append(_Separator(""))
                lines.extend(child_lines)
            return lines

        if block_type == BLOCK_TYPE_CODE:
            text = parser.text_from_block(block, strip=False)
            code_block = block.get("code") or {}
            language = code_block.get("language")
            fence = "```"
            if isinstance(language, str) and language.strip():
                fence = f"```{language.strip()}"
            raw_lines = [fence]
            raw_lines.extend(text.splitlines() or [""])
            raw_lines.append("```")
            return self._prefix_lines(prefix, raw_lines, keep_blank=keep_blank)

        if block_type == BLOCK_TYPE_SHEET:
            block_id = str(block.get("block_id") or "")
            sheet_lines = sheet_tables.get(block_id) or self._sheet_helper.sheet_placeholder_lines(block)
            return self._prefix_lines(prefix, sheet_lines, keep_blank=keep_blank)

        if block_type == BLOCK_TYPE_ADD_ONS:
            addon_lines = self._sheet_helper.render_add_ons_block(block)
            if not addon_lines:
                return []
            return self._prefix_lines(prefix, addon_lines, keep_blank=keep_blank)

        if block_type == BLOCK_TYPE_TABLE:
            table_lines = self._render_table(
                block,
                parser,
                document_id,
                images,
                attachments,
                base_dir=base_dir,
                link_map=link_map,
                sheet_tables=sheet_tables,
            )
            if not table_lines:
                return []
            return self._prefix_lines(prefix, table_lines, keep_blank=keep_blank)

        if block_type == BLOCK_TYPE_IMAGE:
            image = block.get("image") or {}
            token = image.get("token")
            if not token:
                raise RuntimeError("图片块缺少有效身份")
            filename = f"{token}.png"
            if base_dir:
                output_path = base_dir / self._assets_relative / document_id / filename
            else:
                output_path = self._assets_root / document_id / filename
            relative_path = self._assets_relative / document_id / filename
            resource = _Resource(token, output_path, relative_path)
            images.append(resource)
            line = parser.render_link("", resource.marker, image=True)
            return [self._line_with_prefix(prefix, line, keep_blank=keep_blank)]

        if block_type == BLOCK_TYPE_FILE:
            token, name = self._extract_file_info(block)
            if not token or not name:
                raise RuntimeError("附件块缺少身份或名称")
            safe_name = sanitize_filename(name)
            if base_dir and token in link_map:
                rel_link = self._relative_link(base_dir, link_map[token])
                line = parser.render_link(name, _md_path(Path(rel_link)))
                return [self._line_with_prefix(prefix, line, keep_blank=keep_blank)]
            if not base_dir:
                return [self._line_with_prefix(prefix, name, keep_blank=keep_blank)]
            attachments_dir = base_dir / self._attachments_dir_name
            rel = Path(self._attachments_dir_name) / safe_name
            resource = _Resource(token, attachments_dir / safe_name, rel)
            attachments.append(resource)
            line = parser.render_link(name, resource.marker)
            return [self._line_with_prefix(prefix, line, keep_blank=keep_blank)]

        if block_type == BLOCK_TYPE_DIVIDER:
            return [self._line_with_prefix(prefix, "---", keep_blank=keep_blank)]

        if block_type in (BLOCK_TYPE_QUOTE, BLOCK_TYPE_CALLOUT, BLOCK_TYPE_QUOTE_CONTAINER):
            return self._render_quote_container(
                block,
                parser,
                document_id,
                images,
                attachments,
                base_dir=base_dir,
                link_map=link_map,
                base_indent=base_indent,
                quote_prefix=quote_prefix,
                sheet_tables=sheet_tables,
            )

        if block_type in (BLOCK_TYPE_GRID, BLOCK_TYPE_GRID_COLUMN):
            children = parser.children_ids(block.get("block_id", ""))
            if children:
                return self._render_block_ids(
                    children,
                    parser,
                    document_id,
                    images,
                    attachments,
                    base_dir=base_dir,
                    link_map=link_map,
                    base_indent=base_indent,
                    quote_prefix=quote_prefix,
                    sheet_tables=sheet_tables,
                )
            return []

        children = parser.children_ids(block.get("block_id", ""))
        if children:
            return self._render_block_ids(
                children,
                parser,
                document_id,
                images,
                attachments,
                base_dir=base_dir,
                link_map=link_map,
                base_indent=base_indent,
                quote_prefix=quote_prefix,
                sheet_tables=sheet_tables,
            )

        fallback_text = parser.text_from_block(block, strip=False)
        if fallback_text:
            return self._prefix_lines(
                prefix,
                self._split_multiline_text(fallback_text),
                keep_blank=keep_blank,
            )

        return []

    def _render_quote_container(
        self,
        block: dict,
        parser: DocxParser,
        document_id: str,
        images: list[_Resource],
        attachments: list[_Resource],
        *,
        base_dir: Path | None,
        link_map: Mapping[str, Path],
        base_indent: str,
        quote_prefix: str,
        sheet_tables: dict[str, list[str]],
    ) -> list[str]:
        new_quote_prefix = f"{quote_prefix}> "
        blank_line = new_quote_prefix.rstrip()
        buffer = _LineBuffer(blank_line=blank_line)

        text = parser.text_from_block(block, strip=False)
        if text:
            prefix = f"{new_quote_prefix}{base_indent}"
            buffer.add_block([self._line_with_prefix(prefix, text, keep_blank=True)])

        children = parser.children_ids(block.get("block_id", ""))
        if children:
            child_lines = self._render_block_ids(
                children,
                parser,
                document_id,
                images,
                attachments,
                base_dir=base_dir,
                link_map=link_map,
                base_indent=base_indent,
                quote_prefix=new_quote_prefix,
                sheet_tables=sheet_tables,
            )
            buffer.add_block(child_lines)

        return buffer.lines

    def _render_table(
        self,
        block: dict,
        parser: DocxParser,
        document_id: str,
        images: list[_Resource],
        attachments: list[_Resource],
        *,
        base_dir: Path | None,
        link_map: Mapping[str, Path],
        sheet_tables: dict[str, list[str]],
    ) -> list[str]:
        table = block.get("table") or {}
        raw_cells = table.get("cells") or []
        cells = self._flatten_table_cells(raw_cells)
        if not cells:
            cells = block.get("children") or []
        prop = table.get("property") or {}
        rows = int(prop.get("row_size") or 0)
        cols = int(prop.get("column_size") or 0)
        if rows <= 0 or cols <= 0:
            return []

        matrix = [["" for _ in range(cols)] for _ in range(rows)]
        for idx, cell_id in enumerate(cells):
            row_index = idx // cols
            col_index = idx % cols
            if row_index >= rows:
                continue
            matrix[row_index][col_index] = self._render_table_cell(
                cell_id,
                parser,
                document_id,
                images,
                attachments,
                base_dir=base_dir,
                link_map=link_map,
                sheet_tables=sheet_tables,
            )

        header = "| " + " | ".join(matrix[0]) + " |"
        separator = "| " + " | ".join(["---"] * cols) + " |"
        body = ["| " + " | ".join(row) + " |" for row in matrix[1:]]
        return [header, separator, *body]

    def _render_table_cell(
        self,
        cell_id: str,
        parser: DocxParser,
        document_id: str,
        images: list[_Resource],
        attachments: list[_Resource],
        *,
        base_dir: Path | None,
        link_map: Mapping[str, Path],
        sheet_tables: dict[str, list[str]],
    ) -> str:
        cell = parser.get_block(cell_id)
        if not cell:
            return ""
        parser.rendered.add(cell_id)
        children = cell.get("children") or []
        if children:
            lines = self._render_block_ids(
                children,
                parser,
                document_id,
                images,
                attachments,
                base_dir=base_dir,
                link_map=link_map,
                base_indent="",
                quote_prefix="",
                sheet_tables=sheet_tables,
            )
            visible = [line for line in lines if not (isinstance(line, _Separator) and not line)]
            if not visible:
                return ""
            formatted = [self._format_table_cell_line(line) for line in visible]
            return "<br>".join(formatted)
        text = parser.collect_text(cell_id)
        return _normalize_table_cell_text(text)

    @staticmethod
    def _flatten_table_cells(cells: object) -> list[str]:
        if not isinstance(cells, list):
            return []
        flattened: list[str] = []
        for cell in cells:
            if isinstance(cell, list):
                for inner in cell:
                    if isinstance(inner, str):
                        flattened.append(inner)
            elif isinstance(cell, str):
                flattened.append(cell)
        return flattened

    @staticmethod
    def _format_table_cell_line(line: str) -> str:
        if not line:
            return ""
        # Only unescaped separators end a cell. Keep literal backslashes.
        line = re.sub(r"(\\*)\|", lambda m: m[1] + ("\\" if len(m[1]) % 2 == 0 else "") + "|", line)
        stripped = line.lstrip(" ")
        if stripped == line:
            return line
        leading = len(line) - len(stripped)
        return f"{'&nbsp;' * leading}{stripped}"

    def _build_link_rewriter(
        self, base_dir: Path | None, link_map: Mapping[str, Path]
    ) -> Callable[[str], str] | None:
        if base_dir is None or not link_map:
            return None
        def _rewrite(url: str) -> str:
            # Look up one complete object ID. Substrings in query parameters,
            # unrelated domains and longer tokens never identify a binding.
            parsed = direct_link(url)
            if parsed is None:
                return url
            kind, token, suffix = parsed
            permit = getattr(link_map, "permits_url", None)
            if permit is not None and not permit(kind, token):
                return url
            target = link_map.get(token)
            if target is None:
                return url
            relative = self._relative_link(base_dir, target)
            local = markdown_href(_md_path(Path(relative)) + suffix)
            capture = getattr(link_map, "capture_url", None)
            return capture(url, local) if capture is not None else local

        return _rewrite

    @staticmethod
    def _relative_link(base_dir: Path, target: Path) -> str:
        try:
            rel = os.path.relpath(target, start=base_dir)
            return Path(rel).as_posix()
        except ValueError:
            return target.as_posix()

    @staticmethod
    def _extract_file_info(block: dict) -> tuple[str | None, str | None]:
        file_info = block.get("file")
        if isinstance(file_info, dict):
            token = file_info.get("token") or file_info.get("file_token")
            name = (
                file_info.get("name")
                or file_info.get("title")
                or file_info.get("file_name")
            )
            if not name and token:
                ext = file_info.get("file_extension") or file_info.get("extension")
                name = f"{token}.{ext}" if ext else str(token)
            if token:
                token = str(token)
            if name:
                name = str(name)
            return token, name

        for value in block.values():
            if not isinstance(value, dict):
                continue
            token = value.get("token") or value.get("file_token")
            name = value.get("name") or value.get("title") or value.get("file_name")
            if not name and token:
                ext = value.get("file_extension") or value.get("extension")
                name = f"{token}.{ext}" if ext else str(token)
            if token and name:
                return str(token), str(name)

        return None, None

    @staticmethod
    def _line_with_prefix(prefix: str, content: str, *, keep_blank: bool) -> str:
        if content:
            return f"{prefix}{content}"
        if keep_blank and prefix:
            return prefix.rstrip()
        return ""

    @staticmethod
    def _prefix_lines(prefix: str, lines: list[str], *, keep_blank: bool) -> list[str]:
        if not prefix:
            return lines
        blank_value = prefix.rstrip() if keep_blank else ""
        return [prefix + line if line else blank_value for line in lines]

    @staticmethod
    def _split_multiline_text(text: str) -> list[str]:
        normalized = (
            text.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\u2028", "\n")
            .replace("\u2029", "\n")
            .replace("\u000b", "\n")
        )
        lines = normalized.split("\n")
        return lines if lines else [""]

    async def close(self) -> None:
        close = getattr(self._downloader, "close", None)
        if close:
            await close()
        file_close = getattr(self._file_downloader, "close", None)
        if file_close:
            await file_close()
        sheet_close = getattr(self._sheet_service, "close", None)
        if sheet_close:
            await sheet_close()
__all__ = ["DocxParser", "DocxTranscoder", "MediaDownloader"]
