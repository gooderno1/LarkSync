"""Read-only scope projections. No Drive requests, body persistence or sync scheduling."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Literal
from urllib.parse import unquote

from pydantic import BaseModel, Field

from src.core.sync_path_policy import should_ignore_sync_path
from src.services.markdown_references import destinations
from src.services.sync_path_mode import path_supports_direction
from src.services.sync_scope import exceeds_upload_limit, in_scope, upload_limit_mib

if TYPE_CHECKING:
    from src.services.sync_task_service import SyncTaskItem

Reason = Literal["oversized", "leaving", "excluded", "unavailable_reference", "unreadable", "bound", "eligible"]


class PreviewItem(BaseModel):
    path: str
    reason: Reason
    size_bytes: int
    source_path: str | None = None


class ScopePreview(BaseModel):
    max_upload_mib: int
    scanned_count: int = 0
    eligible_count: int = 0
    eligible_bytes: int = 0
    excluded_count: int = 0
    oversized_count: int = 0
    oversized_bytes: int = 0
    bound_count: int = 0
    leaving_count: int = 0
    reference_count: int = 0
    unavailable_reference_count: int = 0
    unreadable_count: int = 0
    truncated: bool = False
    items: list[PreviewItem] = Field(default_factory=list)


def iter_local_targets(path: Path, markdown: str) -> Iterator[Path]:
    """Preserve occurrences, including page fragments, but resolve only local paths."""
    for dest in destinations(markdown):
        raw = re.split(r"[?#]", dest.value, maxsplit=1)[0].strip()
        if not raw or raw.startswith("//"):
            continue
        if raw.lower().startswith("file://"):
            raw = raw[7:]
            if not raw.startswith("/"):
                continue
            raw = re.sub(r"^/([a-zA-Z]:/)", r"\1", raw)
        elif re.match(r"^[a-zA-Z][a-zA-Z0-9.+-]*:", raw) and not re.match(r"^[a-zA-Z]:[/\\]", raw):
            continue
        value = unquote(raw).replace("\\ ", " ")
        if not value or "\x00" in value:
            continue
        if dest.syntax == "wiki" and not Path(value).suffix:
            value += ".md"
        yield Path(os.path.abspath(path.parent / value))


def _unsafe(info: os.stat_result) -> bool:
    # Avoid dereferencing junctions or hydrating offline files just for an estimate.
    return bool(stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & (0x400 | 0x1000 | 0x40000 | 0x400000))


def scan_scope(task: SyncTaskItem, bindings: dict[Path, int | None], *, ignore_hidden: bool = True) -> ScopePreview:
    root = Path(task.local_path)
    result = ScopePreview(max_upload_mib=upload_limit_mib(task))
    examples: dict[Reason, dict[tuple[str, str | None], PreviewItem]] = {
        key: {} for key in ("unavailable_reference", "oversized", "unreadable", "leaving",
                             "bound", "eligible", "excluded")
    }
    pending = dict(bindings)
    eligible: set[Path] = set()
    markdown: list[tuple[Path, int]] = []

    def ignored(path: Path) -> bool:
        return should_ignore_sync_path(task_root=root, path=path, ignored_subpaths=task.ignored_subpaths,
                                       ignore_hidden_cache_paths=ignore_hidden)

    def example(path: Path, reason: Reason, size: int = 0, source: Path | None = None) -> None:
        relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else "（任务目录外）"
        origin = source.relative_to(root).as_posix() if source else None
        group = examples[reason]
        if (relative, origin) in group:
            return
        if len(group) >= 100:
            result.truncated = True
            return
        group[relative, origin] = PreviewItem(path=relative, size_bytes=size, reason=reason, source_path=origin)

    def unreadable(path: Path) -> None:
        result.unreadable_count += 1
        example(path, "unreadable")

    def leaving(path: Path, size: int) -> None:
        result.leaving_count += 1
        example(path, "leaving", size)

    def walk(directory: Path) -> None:
        try:
            with os.scandir(directory) as entries:
                listing = sorted(entries, key=lambda e: e.name)
        except OSError:
            unreadable(directory)
            return
        for entry in listing:
            path = Path(entry.path)
            if ignored(path):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                unreadable(path)
                continue
            if _unsafe(info):
                unreadable(path)
                continue
            if stat.S_ISDIR(info.st_mode):
                walk(path)
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            size = info.st_size
            result.scanned_count += 1
            bound = path in pending
            pending.pop(path, None)
            if not in_scope(task, path):
                result.excluded_count += 1
                example(path, "excluded", size)
            elif exceeds_upload_limit(task, path, size=size) and path_supports_direction(
                task, path, "upload", check_size=False
            ):
                result.oversized_count += 1
                result.oversized_bytes += size
                example(path, "oversized", size)
            elif path_supports_direction(task, path, "upload", check_size=False):
                result.eligible_count += 1
                result.eligible_bytes += size
                result.bound_count += int(bound)
                eligible.add(path)
                example(path, "bound" if bound else "eligible", size)
                if path.suffix.casefold() == ".md":
                    markdown.append((path, size))
                continue
            else:
                result.excluded_count += 1
                example(path, "excluded", size)
                # A download-only mapping remains active in the download direction.
                continue
            if bound:
                leaving(path, size)

    walk(root)
    for path, size in pending.items():
        if path.is_relative_to(root) and (ignored(path) or not in_scope(task, path)
                                         or exceeds_upload_limit(task, path, size=size or 0)):
            leaving(path, size or 0)

    for source, size in markdown:
        try:
            if size > 8 * 1024**2 or source.resolve(strict=True) != source or _unsafe(source.lstat()):
                unreadable(source)
                continue
            with source.open("rb") as stream:
                raw = stream.read(size + 1)
            if len(raw) != size:
                unreadable(source)
                continue
            for target in iter_local_targets(source, raw.decode("utf-8-sig")):
                result.reference_count += 1
                if target not in eligible:
                    result.unavailable_reference_count += 1
                    example(target, "unavailable_reference", source=source)
        except (OSError, UnicodeError, ValueError, RuntimeError):
            unreadable(source)
    result.items = [item for group in examples.values() for item in group.values()]
    return result
