from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

_LOCAL_TEMP_FILE_PREFIXES = ("~$",)
_LOCAL_TEMP_FILE_SUFFIXES = (
    ".tmp",
    ".temp",
    ".swp",
    ".swo",
    ".part",
    ".crdownload",
    ".download",
)
_LOCAL_TEMP_FILE_NAMES = {
    ".ds_store",
    "desktop.ini",
    "thumbs.db",
}


def is_temporary_local_name(name: str) -> bool:
    lowered = (name or "").strip().lower()
    if not lowered:
        return False
    if lowered in _LOCAL_TEMP_FILE_NAMES:
        return True
    if lowered.startswith(_LOCAL_TEMP_FILE_PREFIXES):
        return True
    if lowered.startswith(".~lock.") and lowered.endswith("#"):
        return True
    return lowered.endswith(_LOCAL_TEMP_FILE_SUFFIXES)


def is_hidden_or_cache_relative_path(relative: Path) -> bool:
    for part in relative.parts:
        cleaned = part.strip()
        if not cleaned or cleaned == ".":
            continue
        if cleaned.startswith(".") or cleaned.lower() in {"__pycache__", "node_modules"}:
            return True
    return False


def in_protected_history(path: Path) -> bool:
    # Keep the fast path free of filesystem calls for large task scans.
    if "history" not in {part.casefold() for part in path.parts}:
        return False
    from src.core.paths import data_dir

    folder = data_dir() / "history"
    return path.is_relative_to(folder) or path.resolve().is_relative_to(folder.resolve())


def should_ignore_sync_path(
    *,
    task_root: str | Path,
    path: Path,
    ignored_subpaths: Iterable[str] = (),
    ignore_hidden_cache_paths: bool,
    local_trash_dir_name: str = ".larksync_trash",
    cloud_md_mirror_folder_name: str = "_LarkSync_MD_Mirror",
) -> bool:
    try:
        relative = path.relative_to(Path(task_root))
    except ValueError:
        return True
    if is_temporary_local_name(relative.name) or in_protected_history(path):
        return True
    lowered = {part.lower() for part in relative.parts}
    if (
        "assets" in lowered
        or "attachments" in lowered
        or "figures" in lowered
        or "插图" in relative.parts
        or local_trash_dir_name.lower() in lowered
        or cloud_md_mirror_folder_name.lower() in lowered
    ):
        return True
    if ignore_hidden_cache_paths and is_hidden_or_cache_relative_path(relative):
        return True
    relative_parts = tuple(part.lower() for part in relative.parts if part and part != ".")
    for ignored in ignored_subpaths:
        ignored_parts = tuple(
            part.lower()
            for part in Path(str(ignored).replace("\\", "/")).parts
            if part and part != "."
        )
        if ignored_parts and relative_parts[: len(ignored_parts)] == ignored_parts:
            return True
    return False


def iter_sync_local_files(
    root: Path, *, should_ignore: Callable[[Path], bool],
) -> Iterator[Path]:
    """先剪枝忽略目录，再枚举文件；不遍历依赖库或其目录链接。"""
    if should_ignore(root):
        return
    for directory, subdirs, filenames in os.walk(root, topdown=True, followlinks=False):
        parent = Path(directory)
        subdirs[:] = [name for name in subdirs if not should_ignore(parent / name)]
        for name in filenames:
            path = parent / name
            if not should_ignore(path) and path.is_file():
                yield path


__all__ = [
    "iter_sync_local_files",
    "is_hidden_or_cache_relative_path",
    "is_temporary_local_name",
    "should_ignore_sync_path",
]
