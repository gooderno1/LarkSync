from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

_MUTATING_EVENT_TYPES = {"created", "modified", "moved", "deleted"}


@dataclass
class FileChangeEvent:
    event_type: str
    src_path: str
    dest_path: str | None
    timestamp: float
    is_directory: bool = False


class DebounceFilter:
    def __init__(self, window_seconds: float = 2.0) -> None:
        self._window = window_seconds
        self._last_seen: dict[str, tuple[float, str]] = {}
        self._guard = threading.RLock()
        self._next_cleanup = 0.0

    def prune(self, now: float) -> None:
        with self._guard:
            self._prune(now)

    def _prune(self, now: float) -> None:
        # 只清理已过期项，突发时不能驱逐仍受保护的路径。
        if now >= self._next_cleanup:
            self._last_seen = {p: t for p, t in self._last_seen.items() if now - t[0] < self._window}
            self._next_cleanup = now + max(1.0, self._window)

    def should_emit(self, path: str, now: float | None = None, *, kind: str = "") -> bool:
        now = now if now is not None else time.time()
        with self._guard:
            self._prune(now)
            last = self._last_seen.get(path)
            # Windows 原子保存可能依次发出 deleted、moved。不同类型必须分别送达。
            # 只有已送达的事件才能开始下一窗口，避免连续编辑永久延长抑制期。
            if last is not None and last[1] == kind and 0 <= now - last[0] < self._window:
                return False
            self._last_seen[path] = (now, kind)
            return True


class IgnoreRegistry:
    def __init__(self, ttl_seconds: float = 5.0) -> None:
        self._ttl = ttl_seconds
        self._entries: dict[str, float] = {}
        self._next_cleanup = 0.0
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        if now >= self._next_cleanup:
            self._entries = {p: t for p, t in self._entries.items() if t >= now}
            self._next_cleanup = now + max(1.0, self._ttl)

    def add(self, path: str, ttl_seconds: float | None = None, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        ttl = ttl_seconds if ttl_seconds is not None else self._ttl
        with self._lock:
            self._prune(now)
            self._entries[path] = now + ttl

    def is_ignored(self, path: str, now: float | None = None) -> bool:
        now = now if now is not None else time.time()
        with self._lock:
            self._prune(now)
            return self._entries.get(path, float("-inf")) >= now


def recheck_muted_file(event: FileChangeEvent) -> bool:
    """写回静默期内用户也可以保存。对仍在的文件交给同步引擎核对内容。"""
    if event.is_directory:
        return False
    source = Path(event.src_path)
    if any(part.startswith((".larksync-stage-", ".larksync-recovery-")) for part in source.parts):
        return False
    target = Path(event.dest_path or event.src_path)
    return target.is_file() and not target.is_symlink()


class FileEventHandler(FileSystemEventHandler):
    def __init__(
        self,
        on_event: Callable[[FileChangeEvent], None],
        debounce: DebounceFilter,
        ignore: IgnoreRegistry,
        *,
        recheck_writes: bool = False,
    ) -> None:
        super().__init__()
        self._recheck_writes = recheck_writes
        self._on_event = on_event
        self._debounce = debounce
        self._ignore = ignore

    def on_any_event(self, event) -> None:
        event_type = str(getattr(event, "event_type", "unknown"))
        if event_type not in _MUTATING_EVENT_TYPES:
            return
        is_directory = bool(getattr(event, "is_directory", False))
        src_path = str(getattr(event, "src_path", "")) or ""
        # 流式写入的临时文件及最终替换属于同一次下行，慢速下载可能超过静默期。
        if src_path and not is_directory and Path(src_path).match(".larksync-*.part"):
            return
        dest_path = getattr(event, "dest_path", None)
        dest_path_str = str(dest_path) if dest_path else ""
        primary_path = dest_path_str or src_path
        if not primary_path:
            return
        payload = FileChangeEvent(
            event_type=event_type,
            src_path=src_path,
            dest_path=dest_path_str if dest_path_str else None,
            timestamp=time.time(),
            is_directory=is_directory,
        )
        muted = self._ignore.is_ignored(primary_path) or (src_path and self._ignore.is_ignored(src_path))
        if muted and not (self._recheck_writes and recheck_muted_file(payload)):
            return
        if self._debounce.should_emit(primary_path, now=payload.timestamp, kind=event_type):
            self._on_event(payload)


class WatcherService:
    def __init__(
        self,
        root_path: Path,
        on_event: Callable[[FileChangeEvent], None],
        debounce_seconds: float = 2.0,
        ignore_seconds: float = 5.0,
        *,
        recheck_writes: bool = False,
    ) -> None:
        self._root_path = root_path
        self._debounce = DebounceFilter(window_seconds=debounce_seconds)
        self._ignore = IgnoreRegistry(ttl_seconds=ignore_seconds)
        self._handler = FileEventHandler(on_event, self._debounce, self._ignore, recheck_writes=recheck_writes)
        if sys.platform == "win32":
            # Watchdog 的 Windows 监听标志按进程共享。只读哈希校验可能更新
            # NTFS 访问时间。保留写入、大小、属性、创建及改名等通知。
            from watchdog.observers import winapi

            winapi.WATCHDOG_FILE_NOTIFY_FLAGS &= ~winapi.FILE_NOTIFY_CHANGE_LAST_ACCESS
        self._observer = Observer()

    @property
    def root_path(self) -> Path:
        return self._root_path

    def start(self) -> None:
        self._observer.schedule(self._handler, str(self._root_path), recursive=True)
        self._observer.start()

    def stop(self) -> None:
        self._observer.stop()
        self._observer.join(timeout=5)

    def silence(self, path: Path, ttl_seconds: float | None = None) -> None:
        self._ignore.add(str(path), ttl_seconds=ttl_seconds)

    def prune(self) -> None:
        self._debounce.prune(time.time())

    def is_running(self) -> bool:
        return self._observer.is_alive()


__all__ = [
    "DebounceFilter",
    "FileChangeEvent",
    "IgnoreRegistry",
    "WatcherService",
]
