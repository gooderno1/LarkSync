"""Publish a link to a verified Drive object, never a copy per Markdown occurrence."""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from src.services.docx_markdown_asset_service import (
    IMAGE_SUFFIXES, DocxMarkdownAssetService, MarkdownInlineResource, _iter_markdown_inline_resources,
)
from src.services.docx_parser import decode_link, direct_link
from src.services.drive_service import DriveService
from src.services.file_workspace import checked_path, confirmed_member
from src.services.markdown_identity import direction_allowed
from src.services.sync_link_service import SyncLinkItem, SyncLinkService
from src.services.sync_path_mode import allows_resource_upload, source_task
from src.services.sync_task_service import SyncTaskItem
from src.services.transfer_guard import signature


@dataclass(frozen=True)
class _Reference:
    item: MarkdownInlineResource
    path: Path
    suffix: str


@dataclass(frozen=True)
class _Original:
    link: SyncLinkItem
    url: str


def local_references(markdown: str, base: Path) -> Iterator[_Reference]:
    for image in (False, True):
        for item in _iter_markdown_inline_resources(markdown, image=image):
            ref = re.sub(r"""\s+(?:"[^"]*"|'[^']*'|\([^()]*\))\s*$""", "", item.ref.strip())
            if ref.startswith("<") and ref.endswith(">"):
                ref = ref[1:-1]
            if not ref or ref.startswith("#"):
                continue
            if re.match(r"(?i)^[a-z][a-z0-9+.-]+:", ref) and not ref.lower().startswith("file://"):
                continue
            path = DocxMarkdownAssetService.resolve_image_path(ref, base)
            ext = path.suffix.lower()
            if ext == ".md" or (image and ext in IMAGE_SUFFIXES):
                continue
            if not ext and not path.is_file():
                continue
            suffix = ref[len(re.split(r"[?#]", ref, maxsplit=1)[0]):]
            if suffix and not (ext == ".pdf" and re.fullmatch(r"#page=[1-9][0-9]*", suffix)):
                raise RuntimeError("本地文件引用含无法无损还原的参数，已保留原文档")
            yield _Reference(item, Path(os.path.abspath(path)), suffix)


def _destination(task: SyncTaskItem, path: Path) -> Path:
    root = Path(task.local_path)
    if not path.is_relative_to(root):
        raise RuntimeError("引用原件不在当前任务目录内，未转换")
    target = checked_path(root, path.relative_to(root).as_posix())
    if not allows_resource_upload(target, task):
        raise RuntimeError("引用原件禁止上传，未发布链接")
    if not target.is_file():
        raise RuntimeError("引用原件在本地缺失，请检查路径后重试")
    return target


async def _verify(
    path: Path, task: SyncTaskItem, links: SyncLinkService, drive: DriveService,
    *, previous: _Original | None = None,
) -> _Original:
    path = _destination(task, path)
    link = await links.get_by_local_path(str(path))
    if (
        link is None or Path(link.local_path) != path or link.account_id != task.account_id or link.task_id != task.id
        or link.cloud_type != "file" or not link.cloud_token or link.review_pending or link.via_shortcut
        or not direction_allowed(task, link, "upload")
    ):
        raise RuntimeError("引用原件缺少可用的普通文件映射，请先同步原件，未创建内嵌副本")
    if previous is not None and previous.link != link:
        raise RuntimeError("引用原件的映射发生变化，未确认本次转换")
    digest, size, _ = await asyncio.to_thread(signature, path)
    if not size or digest != link.local_hash or size != link.local_size:
        raise RuntimeError("引用原件尚未同步到最新内容，请先完成普通文件同步")
    _, member = await confirmed_member(task, link, drive, links=links)
    url = member.url
    if not url:
        meta = (await drive.batch_query_metas([(link.cloud_token, "file")])).get(link.cloud_token)
        if meta and meta.doc_token == link.cloud_token and meta.doc_type == "file":
            url = meta.url
    if not url or direct_link(url) != ("file", link.cloud_token, ""):
        raise RuntimeError("未取得与引用原件匹配的飞书文件直链，未创建内嵌副本")
    if previous is not None and previous.url != url:
        raise RuntimeError("引用原件地址发生变化，未确认本次转换")
    if not await drive.matches_file(link.cloud_token, expected_hash=digest, expected_size=size):
        raise RuntimeError("引用原件的本地和云端内容不同，未生成链接")
    return _Original(link, url)


@dataclass(frozen=True)
class ReferencePlan:
    originals: dict[Path, _Original]
    task: SyncTaskItem
    links: SyncLinkService
    drive: DriveService

    @classmethod
    async def prepare(
        cls, markdown: str, base: Path, task: SyncTaskItem, links: SyncLinkService, drive: DriveService,
    ) -> ReferencePlan:
        task = source_task(task)
        targets = dict.fromkeys(item.path for item in local_references(markdown, base))
        originals = {path: await _verify(path, task, links, drive) for path in targets}
        return cls(originals, task, links, drive)

    async def recheck(self) -> None:
        for path, original in self.originals.items():
            await _verify(path, self.task, self.links, self.drive, previous=original)


def mark_references(
    markdown: str, base: Path, plan: ReferencePlan | None,
) -> tuple[str, dict[str, tuple[str, str]]]:
    """Opaque markers keep each label and fragment independent of the converter's URL handling."""
    parts: list[str] = []
    fields: dict[str, tuple[str, str]] = {}
    pos = 0
    prefix = "LSREF" + uuid.uuid4().hex
    for ref in sorted(local_references(markdown, base), key=lambda r: r.item.start):
        original = plan.originals.get(ref.path) if plan else None
        if not original:
            raise RuntimeError("引用原件未经核验，未转换为内嵌附件")
        item = ref.item
        if item.start < pos:
            raise RuntimeError("文件引用嵌套，无法确认显示内容，已停止转换")
        marker = f"{prefix}N{len(fields)}Z"
        label = re.sub(r"\\([\\\[\]|])", r"\1", item.label) or ref.path.name
        fields[marker] = label, original.url + ref.suffix
        parts.extend((markdown[pos:item.start], marker))
        pos = item.start + len(item.raw)
    parts.append(markdown[pos:])
    return "".join(parts), fields


def text_elements(blocks: list[dict]) -> Iterator[list[dict]]:
    for block in blocks:
        for payload in block.values():
            if isinstance(payload, dict) and isinstance(payload.get("elements"), list):
                yield payload["elements"]


def restore_references(
    blocks: list[dict], fields: dict[str, tuple[str, str]], roots: list[str],
    children: Callable[[dict], list[str]],
) -> None:
    if not fields:
        return
    expected = dict(fields)
    remaining = iter(fields)
    pattern = re.compile(r"LSREF[a-f0-9]{32}N[0-9]+Z")
    for elements in text_elements([block for _, block in _ordered(blocks, roots, children)]):
        out = []
        for element in elements:
            run = element.get("text_run") or {}
            content = run.get("content") or ""
            cursor = 0
            for match in pattern.finditer(content):
                marker = match[0]
                if marker not in fields:
                    continue
                if marker not in expected:
                    raise RuntimeError("文件引用被重复转换，已停止写入")
                if marker != next(remaining, None):
                    raise RuntimeError("文件引用转换顺序与原文不一致，已停止写入")
                if match.start() > cursor:
                    out.append({"text_run": {**run, "content": content[cursor:match.start()]}})
                label, url = expected.pop(marker)
                style = {**(run.get("text_element_style") or {}), "link": {"url": quote(url, safe="")}}
                out.append({"text_run": {**run, "content": label, "text_element_style": style}})
                cursor = match.end()
            if not cursor:
                out.append(element)
            elif cursor < len(content):
                out.append({"text_run": {**run, "content": content[cursor:]}})
        elements[:] = out
    if expected:
        raise RuntimeError("文件引用在转换中丢失或拆散，已停止写入")


def _links(blocks: list[dict]) -> list[tuple[str, str]]:
    result = []
    for elements in text_elements(blocks):
        for element in elements:
            run = element.get("text_run") or {}
            link = (run.get("text_element_style") or {}).get("link") or {}
            if link.get("url"):
                result.append((run.get("content") or "", decode_link(link["url"])))
    return result


def _ordered(
    items: list[dict], roots: list[str], children: Callable[[dict], list[str]],
) -> Iterator[tuple[tuple[int, ...], dict]]:
    by_id = {item.get("block_id"): item for item in items}
    if len(by_id) != len(items) or any(not key for key in by_id):
        raise RuntimeError("云文档块身份不完整，未删除旧内容")
    pending = [(key, (index,)) for index, key in reversed(list(enumerate(roots)))]
    seen = set()
    while pending:
        node, position = pending.pop()
        if node not in by_id or node in seen:
            raise RuntimeError("云文档块缺失或重复，未删除旧内容")
        seen.add(node)
        block = by_id[node]
        yield position, block
        keys = children(block)
        for index in reversed(range(len(keys))):
            pending.append((keys[index], (*position, index)))


def verified_insertion(
    expected: list[dict], planned: list[str], actual: list[dict], inserted: list[str],
    children: Callable[[dict], list[str]],
) -> None:
    """Only reachable nodes of the inserted subtree prove the replacement, in document order."""
    def located(blocks: list[dict], roots: list[str]):
        return [
            (position, block.get("block_type"), label, url)
            for position, block in _ordered(blocks, roots, children)
            for label, url in _links([block])
        ]

    links = located(expected, planned)
    if len(links) != len(_links(expected)) or links != located(actual, inserted):
        raise RuntimeError("新内容的链接文字、地址、位置或数量不一致，未删除旧内容")
