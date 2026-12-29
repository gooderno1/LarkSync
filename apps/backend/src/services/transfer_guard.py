"""Protect file bytes at the boundaries of a single synchronization operation."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Awaitable, Callable, Iterator

from src.core.account_context import current_account_id
from src.core.paths import data_dir
from src.services.file_hash import calculate_file_hash
from src.services.file_writer import FileWriter
from src.services.upload_limits import PENDING_CREATE

_source: ContextVar[tuple[Path, Path] | None] = ContextVar("upload_snapshot", default=None)
Signature = tuple[str, int, float]


class LocalChangeError(RuntimeError):
    """A writer changed the destination or its confirmed baseline is unavailable."""


def source_for(path: Path) -> Path:
    current = _source.get()
    return current[1] if current and current[0] == path else path


def _stamp(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def signature(path: Path) -> Signature:
    before = path.stat()
    digest = calculate_file_hash(path)
    if _stamp(before) != _stamp(path.stat()):
        raise LocalChangeError("读取期间文件已改变，请保留修改后重新同步")
    return digest, before.st_size, before.st_mtime


def fingerprint(path: Path) -> str | None:
    if path.is_symlink():
        raise LocalChangeError("不替换符号链接")
    try:
        return signature(path)[0]
    except FileNotFoundError:
        return None


@contextmanager
def upload_snapshot(path: Path) -> Iterator[Path]:
    """Nested MD/file dispatch must use the same bytes and the original logical path."""
    current = source_for(path)
    if current != path:
        yield current
        return
    with tempfile.TemporaryDirectory(prefix="larksync-upload-") as folder:
        target = Path(folder) / path.name
        before = path.stat()
        shutil.copyfile(path, target)
        if _stamp(before) != _stamp(path.stat()) or calculate_file_hash(target) != fingerprint(path):
            raise LocalChangeError("生成快照时文件已改变，未上传")
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        reset = _source.set((path, target))
        try:
            yield target
        finally:
            _source.reset(reset)


def _key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def history_dir(task_id: str, path: Path) -> Path:
    account = current_account_id() or "legacy"
    # Combine all three components to fit the Windows path budget.
    identity = "\0".join((account, task_id, os.path.normcase(str(path.absolute()))))
    return data_dir() / "history" / _key(identity)[:40]


def keep_version(task_id: str, path: Path, original: Path, expected: str) -> Path:
    """Persist before overwrite. No hard links to the mutable workspace."""
    root = history_dir(task_id, path)
    root.mkdir(parents=True, exist_ok=True)
    dest = root / expected
    if dest.exists():
        if fingerprint(dest) != expected:
            raise LocalChangeError("历史副本校验失败，停止替换")
        return dest
    fd, tmp = tempfile.mkstemp(dir=root)
    try:
        with os.fdopen(fd, "wb") as out, original.open("rb") as source:
            shutil.copyfileobj(source, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        if calculate_file_hash(tmp) != expected:
            raise LocalChangeError("保留旧版时文件已改变，未覆盖")
        os.replace(tmp, dest)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return dest


@contextmanager
def stage_download(target: Path) -> Iterator[Path]:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".larksync-stage-", dir=target.parent) as temp:
        yield Path(temp) / target.name


def recovery_path(target: Path) -> Path:
    return target.with_name(".larksync-recovery-" + _key(os.path.normcase(target.name))[:24])


def _create_exclusive(stage: Path, target: Path) -> None:
    if os.name == "nt":
        os.rename(stage, target)
    else:
        os.link(stage, target)


def _replace_with_backup(stage: Path, target: Path, backup: Path) -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
        replace.argtypes = (
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.LPVOID,
        )
        replace.restype = wintypes.BOOL
        if not replace(str(target), str(stage), str(backup), 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    # Same directory and filesystem. A competing create can never be replaced.
    os.rename(target, backup)
    _create_exclusive(stage, target)


def recover_swap(task_id: str, target: Path) -> str | None:
    """Recover a interrupted swap without replacing any file which appeared meanwhile."""
    backup = recovery_path(target)
    if not backup.exists():
        return None
    displaced = fingerprint(backup)
    if not displaced:
        raise LocalChangeError("无法核对替换前的实际文件")
    keep_version(task_id, target, backup, displaced)
    if not target.exists():
        _create_exclusive(backup, target)
    if backup.exists() and fingerprint(backup) == displaced:
        backup.unlink()
    return displaced


def install_download(
    task_id: str,
    target: Path,
    stage: Path,
    before: str | None,
    *,
    baseline: str | None,
    use_remote: bool = False,
) -> Signature:
    """Verify the staged content before a final local check and atomic installation."""
    result = signature(stage)
    if not result[1] and before and result[0] != before:
        raise LocalChangeError("云端内容为空，保留本地原文等待核对")
    if fingerprint(target) != before:
        raise LocalChangeError("下载期间本地文件已改变，保留本地修改")
    if before is not None and result[0] != before:
        if before != baseline and not use_remote:
            raise LocalChangeError("本地修改尚未确认，已阻止覆盖")
        keep_version(task_id, target, target, before)

    def commit() -> None:
        if fingerprint(target) != before:
            raise LocalChangeError("提交下载前本地文件已改变，未覆盖")
        if before is None:
            _create_exclusive(stage, target)
        else:
            backup = recovery_path(target)
            if backup.exists() or backup.is_symlink():
                raise LocalChangeError("上次替换未完成，请核对已保留的两版文件")
            try:
                _replace_with_backup(stage, target, backup)
            except Exception:
                recover_swap(task_id, target)
                raise
            if recover_swap(task_id, target) != before:
                raise LocalChangeError("替换瞬间检测到新修改，已保全双方，请核对历史版本")

    FileWriter._run_with_retry(target, commit)
    if fingerprint(target) != result[0]:
        raise LocalChangeError("提交后检测到新的本地修改，未确认同步状态")
    return result


class CreationGuard:
    """Durable intent for non-idempotent creation, scoped by account, task, path and role."""

    def __init__(self, task_id: str, path: Path, role: str) -> None:
        self.path = history_dir(task_id, path) / f".{role}.pending"
        self._intent: str | None = None

    def legacy(self) -> tuple[str, int, int] | None:
        """Only pre-1.3.2 ordinary-file markers are eligible for historical evidence."""
        if self.path.name != ".file.pending" or self.path.is_symlink():
            return None
        try:
            stat = self.path.stat()
            if stat.st_size != 64:
                return None
            previous = self.path.read_bytes()
        except FileNotFoundError:
            return None
        if not re.fullmatch(b"[a-f0-9]{64}", previous) or _stamp(self.path.stat()) != _stamp(stat):
            return None
        return previous.decode("ascii"), stat.st_mtime_ns, stat.st_ino

    def begin(self, digest: str, *, rejected: tuple[str, int, int] | None = None) -> None:
        self.path.parent.mkdir(exist_ok=True, parents=True)
        intent = f"v2:{uuid.uuid4().hex}:{digest}"
        # Never expose a window with no pending marker when retrying an old rejection.
        target = self.path.with_suffix(".rearming") if rejected else self.path
        created = False
        try:
            with target.open("x", encoding="ascii") as stream:
                created = True
                stream.write(intent)
                stream.flush()
                os.fsync(stream.fileno())
            if rejected:
                if self.legacy() != rejected:
                    raise RuntimeError("上次创建保护记录已变化，已阻止重复创建")
                os.replace(target, self.path)
                created = False
            self._intent = intent
        except FileExistsError as exc:
            raise RuntimeError(PENDING_CREATE) from exc
        finally:
            if rejected and created:
                target.unlink(missing_ok=True)

    @contextmanager
    def request(self) -> Iterator[None]:
        from src.services.file_uploader import UploadRejected

        try:
            yield
        except UploadRejected:
            if self._intent:
                self.finish()
            raise

    def finish(self) -> None:
        if self._intent is not None and self.path.read_text(encoding="ascii") != self._intent:
            raise RuntimeError("创建保护记录已更改，请先核对结果")
        self.path.unlink(missing_ok=True)


async def publish_mirror(
    task_id: str, path: Path, uploader, parent: str, existing: list, *,
    verify_existing: Callable[..., Awaitable[bool]] | None = None,
) -> bool:
    """Return whether bytes were published. Only version mirrors owned by this binding."""
    import json

    receipt = history_dir(task_id, path) / ".mirror.json"
    prior = json.loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else {}
    token = prior.get("token")

    def direct(item) -> bool:
        return bool(
            item.type == "file" and item.name == path.name and item.token
            and not getattr(item, "shortcut_info", None)
            and getattr(item, "parent_token", None) in (None, parent)
        )

    guard = CreationGuard(task_id, path, "mirror")
    if token and (
        sum(item.token == token for item in existing) != 1
        or not any(item.token == token and direct(item) for item in existing)
    ):
        raise RuntimeError("未找到已验证的镜像身份，请核对后重试")
    if existing and not token:
        # Equal bytes are sufficient to skip this write, never to take over another file.
        if (
            verify_existing and len(existing) == 1 and direct(existing[0])
            and getattr(existing[0], "parent_token", None) == parent
            and not guard.path.exists() and not guard.path.is_symlink() and not receipt.exists()
        ):
            digest, size, _ = signature(source_for(path))
            if size and await verify_existing(existing[0].token, expected_hash=digest, expected_size=size):
                return False
        raise RuntimeError("存在未确认归属的同名镜像，未覆盖或创建另一份镜像")
    if not token:
        guard.begin(calculate_file_hash(source_for(path)))
    with guard.request():
        result = await uploader.publish_snapshot(
            source_for(path),
            parent,
            existing_token=token,
            expected_hash=prior.get("sha256"),
            expected_size=prior.get("size"),
        )
    if not token and any(item.token == result.file_token for item in existing):
        raise RuntimeError("镜像创建回执指向已有文件，已停止绑定")
    fd, tmp = tempfile.mkstemp(dir=receipt.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(
                {
                    "token": result.file_token,
                    "sha256": result.file_hash,
                    "size": source_for(path).stat().st_size,
                },
                out,
            )
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, receipt)
        if not token:
            guard.finish()
        return not token or bool(result.version)
    finally:
        Path(tmp).unlink(missing_ok=True)
