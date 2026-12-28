"""Allocate each Markdown representation a stable path without using modification times as identity."""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from src.services.path_sanitizer import sanitize_filename, sanitize_path_segment
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_path_mode import (
    SyncDirection,
    path_supports_direction,
    source_task,
)
from src.services.sync_task_service import SyncTaskItem


def docx_filename(name: str) -> str:
    if name.lower().endswith(".md"):
        return sanitize_filename(name)
    if name.lower().endswith((".docx", ".doc")):
        return sanitize_path_segment(Path(name).stem) + ".md"
    return sanitize_filename(name) + ".md"


def natural_path(path: Path, kind: str, cloud_name: str | None) -> Path:
    if not cloud_name:
        return path
    name = docx_filename(cloud_name) if kind in {"doc", "docx"} else sanitize_filename(cloud_name)
    return path.with_name(name)


def direction_allowed(task: SyncTaskItem, link: SyncLinkItem, direction: SyncDirection) -> bool:
    task = source_task(task)
    actual = Path(link.local_path)
    original = natural_path(actual, link.cloud_type, link.cloud_name)
    from src.core.sync_path_policy import should_ignore_sync_path

    if link.protected_binding or (direction == "upload" and link.via_shortcut):
        return False
    if any(
        should_ignore_sync_path(
            task_root=task.local_path,
            path=path,
            ignored_subpaths=task.ignored_subpaths,
            ignore_hidden_cache_paths=False,
        )
        for path in {actual, original}
    ):
        return False
    return path_supports_direction(task, actual, direction) and (
        original == actual or path_supports_direction(task, original, direction)
    )


def key(path: Path) -> str:
    return unicodedata.normalize("NFC", str(path)).casefold()


@dataclass(frozen=True, slots=True)
class MarkdownEntry:
    token: str
    kind: str
    name: str
    target: Path
    shortcut: bool = False


def owner_candidates(
    links: list[SyncLinkItem], target: Path, name: str,
) -> list[SyncLinkItem]:
    """A same-title alias may be used only in the absence of an exact path."""
    exact = [item for item in links if key(Path(item.local_path)) == key(target)]
    return exact or [
        item for item in links
        if item.cloud_name == name and Path(item.local_path).parent == target.parent
    ]


def plan_paths(entries: dict[int, MarkdownEntry], links: list[SyncLinkItem]) -> dict[int, Path]:
    """Resolve the whole manifest first. A selected subset must produce the same allocation."""
    by_path = {key(Path(link.local_path)): link for link in links}
    by_object: dict[tuple[str, str], list[SyncLinkItem]] = {}
    for link in links:
        by_object.setdefault((link.cloud_token, link.cloud_type), []).append(link)
    reserved = set(by_path)
    reserved.update(key(row.target) for row in entries.values())
    groups: dict[str, list[int]] = {}
    result: dict[int, Path] = {}
    for seq, entry in entries.items():
        bound = by_object.get((entry.token, entry.kind), [])
        old = owner_candidates(bound, entry.target, entry.name)
        if len(old) == 1:
            result[seq] = Path(old[0].local_path)
        else:
            groups.setdefault(key(entry.target), []).append(seq)
    for name in sorted(groups):
        # Real files get their spelling on first sync. Existing bindings always take precedence.
        remaining = sorted(
            groups[name], key=lambda i: (entries[i].shortcut, entries[i].kind != "file", entries[i].token)
        )
        first = entries[remaining[0]]
        if name not in by_path and not first.target.is_dir():
            result[remaining.pop(0)] = first.target
        for seq in remaining:
            item = entries[seq]
            base = item.target
            suffix = "原文件" if item.kind == "file" else "在线文档"
            digest = hashlib.sha256(item.token.encode()).hexdigest()[:8]
            index = 0
            while True:
                disambiguator = "" if not index else f"-{digest}" if index == 1 else f"-{digest}-{index}"
                candidate = base.with_name(f"{base.stem[:64]}（{suffix}）{disambiguator}.md")
                if key(candidate) not in reserved and not candidate.exists() and not candidate.is_symlink():
                    result[seq] = candidate
                    reserved.add(key(candidate))
                    break
                index += 1
    return result
