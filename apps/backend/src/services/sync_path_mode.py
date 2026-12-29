"""Resolve per-object sync directions without changing task or account ownership."""
from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Literal, Callable

from pydantic import BaseModel, ConfigDict, field_validator

from src.core.sync_path_policy import in_protected_history
from src.services.sync_scope import exceeds_upload_limit, in_scope, scope_protects_deletion

if TYPE_CHECKING:
    from src.services.sync_task_service import SyncTaskItem

SyncDirection = Literal["upload", "download"]
_project_target: ContextVar[Callable[[Path], bool] | None] = ContextVar("project_target", default=None)
_resource_task: ContextVar[SyncTaskItem | None] = ContextVar("resource_task", default=None)


@contextmanager
def resource_scope(task: SyncTaskItem):
    """Resolve each attachment against the original task, never the document override."""
    marker = _resource_task.set(task)
    try:
        yield
    finally:
        _resource_task.reset(marker)


def source_task(task: SyncTaskItem) -> SyncTaskItem:
    return _resource_task.get() or task


def current_resource_task() -> SyncTaskItem | None:
    return _resource_task.get()


def allows_resource_upload(
    path: Path, task: SyncTaskItem | None = None, *, size: int | None = None,
) -> bool:
    current = _resource_task.get() or task
    if size is not None and current is not None and exceeds_upload_limit(current, path, size=size):
        return False
    return _allows_resource(path, "upload", current)


@contextmanager
def projected_download_scope(authorize: Callable[[Path], bool]):
    marker = _project_target.set(authorize)
    try:
        yield
    finally:
        _project_target.reset(marker)


def allows_resource_download(path: Path, task: SyncTaskItem | None = None) -> bool:
    check = _project_target.get()
    if check is not None and task is None:
        return check(path)
    return _allows_resource(path, "download", task)


def _allows_resource(path: Path, direction: SyncDirection, task: SyncTaskItem | None) -> bool:
    if in_protected_history(path):
        return False
    task = _resource_task.get() or task
    if task is None:
        return True
    if not path_supports_direction(task, path, direction) or path.is_symlink():
        return False
    relative = _relative_key(task, path)
    if not relative:
        return False
    for ignored in task.ignored_subpaths:
        key = _key(ignored.replace("\\", "/").strip("/"))
        if relative == key or relative.startswith(f"{key}/"):
            return False
    return True


def _key(path: str) -> str:
    return os.path.normcase(path).replace("\\", "/")


class PathSyncRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    kind: Literal["file", "folder"]
    sync_mode: Literal["bidirectional", "download_only", "upload_only"]

    @field_validator("path")
    @classmethod
    def normalize_path(cls, value: str) -> str:
        cleaned = value.strip().replace("\\", "/")
        if cleaned.startswith("/") or PureWindowsPath(cleaned).drive:
            raise ValueError("规则路径必须是任务内相对路径")
        parts = [part for part in cleaned.split("/") if part and part != "."]
        if not parts or any(part == ".." for part in parts):
            raise ValueError("规则路径不能为空或包含父目录跳转")
        if any(char in cleaned for char in ("\x00", "*", "?", ":")):
            raise ValueError("规则必须指向固定文档或文件夹，不能包含通配符或冒号")
        return "/".join(parts)


def normalize_path_rules(root: str, rules: list[PathSyncRule | dict]) -> list[PathSyncRule]:
    base = Path(root).expanduser().resolve(strict=False)
    result: list[PathSyncRule] = []
    seen: set[str] = set()
    for raw in rules:
        rule = PathSyncRule.model_validate(raw)
        key = _key(rule.path)
        if key in seen:
            raise ValueError(f"同一对象只能设置一条同步规则：{rule.path}")
        target = base / rule.path
        if not target.resolve(strict=False).is_relative_to(base):
            raise ValueError("规则目标必须位于本地同步目录内")
        if target.exists() and (target.is_dir() != (rule.kind == "folder")):
            raise ValueError(f"规则对象类型与本地目标不符：{rule.path}")
        result.append(rule)
        seen.add(key)
    return result


def _relative_key(task: SyncTaskItem, path: Path) -> str | None:
    base = Path(os.path.abspath(Path(task.local_path).expanduser()))
    target = Path(os.path.abspath(path.expanduser()))
    try:
        logical = target.relative_to(base)
        resolved = target.resolve(strict=False).relative_to(base.resolve(strict=False))
        if resolved != logical:
            return None
        return _key(resolved.as_posix())
    except (ValueError, RuntimeError, OSError):
        return None


def mode_supports_direction(mode: str, direction: SyncDirection) -> bool:
    return mode in {"bidirectional", f"{direction}_only"}


def task_supports_direction(task: SyncTaskItem, direction: SyncDirection) -> bool:
    return mode_supports_direction(task.sync_mode, direction) or any(
        mode_supports_direction(rule.sync_mode, direction) for rule in task.path_sync_rules
    )


def effective_sync_mode(task: SyncTaskItem, path: Path) -> str:
    if not task.path_sync_rules:
        return task.sync_mode
    return _mode_for_key(task, _relative_key(task, path))


def _mode_for_key(task: SyncTaskItem, relative: str | None) -> str:
    best: tuple[int, int] = (-1, -1)
    mode = task.sync_mode
    for rule in task.path_sync_rules:
        key = _key(rule.path)
        matches = relative == key or (
            rule.kind == "folder" and relative is not None and relative.startswith(f"{key}/")
        )
        rank = (len(key.split("/")), int(rule.kind == "file"))
        if matches and rank > best:
            mode, best = rule.sync_mode, rank
    return mode


def path_supports_direction(
    task: SyncTaskItem, path: Path, direction: SyncDirection, *, check_size: bool = True,
) -> bool:
    if in_protected_history(path) or not in_scope(task, path):
        return False
    if direction == "upload" and check_size and exceeds_upload_limit(task, path):
        return False
    relative = _relative_key(task, path)
    if direction == "upload" and path.suffix.casefold() == ".md" and task.sync_mode != "download_only":
        if task.md_sync_mode == "download_only":
            return False
    return relative is not None and mode_supports_direction(_mode_for_key(task, relative), direction)


def task_for_path(task: SyncTaskItem, path: Path) -> SyncTaskItem:
    mode = effective_sync_mode(task, path)
    md_mode = task.md_sync_mode
    if task.sync_mode == "download_only" and mode_supports_direction(mode, "upload") and md_mode == "download_only":
        md_mode = "native"
    if task.sync_mode == mode and task.md_sync_mode == md_mode:
        return task
    return replace(task, sync_mode=mode, md_sync_mode=md_mode)


def can_delete_path(
    task: SyncTaskItem, path: Path, direction: SyncDirection, *, is_directory: bool = False,
    local_size: int | None = None,
) -> bool:
    if scope_protects_deletion(task, path) or exceeds_upload_limit(task, path):
        return False
    if local_size is not None and exceeds_upload_limit(task, path, size=local_size):
        return False
    if not path_supports_direction(task, path, direction):
        return False
    relative = _relative_key(task, path)
    if relative is None:
        return False
    for ignored in task.ignored_subpaths:
        key = _key(ignored.replace("\\", "/").strip("/"))
        if relative == key or relative.startswith(f"{key}/"):
            return False
        if is_directory and key.startswith(f"{relative}/"):
            return False
    if is_directory:
        if direction == "upload" and task.sync_mode != "download_only" and task.md_sync_mode == "download_only":
            # A deleted directory no longer supplies a complete inventory of its MD files.
            # Only propagate individually verified, eligible child deletions.
            return False
        for rule in task.path_sync_rules:
            key = _key(rule.path)
            if key.startswith(f"{relative}/") and not mode_supports_direction(rule.sync_mode, direction):
                return False
    return True
