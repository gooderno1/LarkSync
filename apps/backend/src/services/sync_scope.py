"""Local, account-independent rules shared by planning and the transfer pipeline."""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.core.config import DEFAULT_MAX_UPLOAD_MIB, UploadLimitMiB

if TYPE_CHECKING:
    from src.services.sync_task_service import SyncTaskItem


def _key(value: str) -> str:
    return os.path.normcase(value).replace("\\", "/")


def _clean(value: str) -> str:
    parts = value.replace("\\", "/").split("/")
    if (PureWindowsPath(value).drive or any(c in value for c in '*?:"<>|\x00')
            or any(not p or p != p.strip() or p.endswith(".") or any(ord(c) < 32 for c in p)
                   for p in parts)):
        raise ValueError("请输入任务内的相对路径，不允许绝对路径、通配符、空段或目录跳转")
    return "/".join(parts)


class ScopePath(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str = Field(max_length=32767)
    kind: Literal["file", "folder"]

    @field_validator("path")
    @classmethod
    def clean_path(cls, value: str) -> str:
        return _clean(value)


class SyncScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    mode: Literal["all", "selected"] = "all"
    root: str = Field(default="", max_length=32767)
    included: tuple[ScopePath, ...] = Field(default=(), max_length=2048)
    max_upload_mib: UploadLimitMiB | None = None
    size_exempt: tuple[ScopePath, ...] = Field(default=(), max_length=2048)

    @field_validator("root")
    @classmethod
    def clean_root(cls, value: str) -> str:
        return _clean(value) if value else ""

    @model_validator(mode="after")
    def check_entries(self) -> SyncScope:
        if self.mode == "all" and (self.root or self.included):
            raise ValueError("指定限定目录或同步项时，必须明确使用仅选定模式 selected")
        for entries in (self.included, self.size_exempt):
            if len({_key(item.path) for item in entries}) != len(entries):
                raise ValueError("同一清单不可重复设置相同路径")
        if self.root and any(not _key(p.path).startswith(_key(self.root) + "/") for p in self.included):
            raise ValueError("选中的文件或文件夹必须位于限定目录内")
        return self


_DEFAULT = SyncScope()


def _scope(task: SyncTaskItem) -> SyncScope:
    scope = getattr(task, "sync_scope", _DEFAULT)
    return scope if isinstance(scope, SyncScope) else SyncScope.model_validate(scope)


def normalize_sync_scope(root: str, scope: SyncScope | dict) -> SyncScope:
    scope = SyncScope.model_validate(scope)
    base = Path(root).expanduser().resolve(strict=False)
    entries = [*scope.included, *scope.size_exempt]
    if scope.root:
        entries.append(ScopePath(path=scope.root, kind="folder"))
    for item in entries:
        target = base / item.path
        try:
            if target.resolve(strict=False) != target or target.is_symlink():
                raise ValueError("范围和大小例外不允许指向链接或重定向目录")
            if target.exists() and not (target.is_dir() if item.kind == "folder" else target.is_file()):
                raise ValueError(f"范围中的对象类型不符：{item.path}")
        except (OSError, RuntimeError) as exc:
            raise ValueError("无法核对范围内的路径") from exc
    return scope


def _relative(task: SyncTaskItem, path: Path) -> str | None:
    base = Path(os.path.abspath(Path(task.local_path).expanduser()))
    try:
        relative = Path(os.path.abspath(path.expanduser())).relative_to(base)
    except ValueError:
        return None
    return _key(relative.as_posix()) if relative.parts else ""


def _matches(entries: tuple[ScopePath, ...], key: str) -> bool:
    return any(key == _key(e.path) or (e.kind == "folder" and key.startswith(_key(e.path) + "/"))
               for e in entries)


def _restricted(scope: SyncScope, key: str) -> bool:
    root = _key(scope.root)
    return scope.mode == "selected" and (not root or key == root or key.startswith(root + "/"))


def in_scope(task: SyncTaskItem, path: Path) -> bool:
    scope = _scope(task)
    key = _relative(task, path)
    return key is not None and (not _restricted(scope, key) or _matches(scope.included, key))


def is_scope_ancestor(task: SyncTaskItem, path: Path) -> bool:
    """Allow discovery of selected children without authorizing the parent as a file."""
    scope = _scope(task)
    key = _relative(task, path)
    return (scope.mode == "selected" and key is not None
            and any(not key or _key(item.path).startswith(key + "/") for item in scope.included))


def scope_protects_deletion(task: SyncTaskItem, path: Path) -> bool:
    # In a partial tree a move out of view cannot be distinguished from a deletion.
    scope = _scope(task)
    key = _relative(task, path)
    return (key is None or _restricted(scope, key) or
            (scope.mode == "selected" and (not key or _key(scope.root).startswith(key + "/"))))


def upload_limit_mib(task: SyncTaskItem) -> int:
    return _scope(task).max_upload_mib or getattr(task, "default_max_upload_mib", DEFAULT_MAX_UPLOAD_MIB)


def exceeds_upload_limit(task: SyncTaskItem, path: Path, *, size: int | None = None) -> bool:
    if size is None:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        except OSError:
            return True
    if size <= upload_limit_mib(task) * 1024 * 1024:
        return False
    key = _relative(task, path)
    return key is None or not _matches(_scope(task).size_exempt, key)
