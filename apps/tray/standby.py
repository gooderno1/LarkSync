"""Windows 托盘持有原端口及文件监听。按需启动单个、仅回环可见的工作进程。"""
from __future__ import annotations

import http.client
import json
import logging
import os
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from apps.tray.config import BACKEND_HOST, BACKEND_PORT, PROJECT_ROOT
from src.core.file_watch import FileChangeEvent, WatcherService
from src.core.paths import data_dir
from src.core.sync_path_policy import should_ignore_sync_path
from src.core.standby import EventJournal, IDLE_SECONDS, WatchKey

log = logging.getLogger(__name__)


class StandbyBackend:
    def __init__(self, window_open: Callable[[], bool]) -> None:
        self.window_open = window_open
        self._lock = threading.RLock()
        self._activity = time.monotonic()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._clients = 0
        self._port = 0
        self._generation = ""
        self._process: subprocess.Popen | None = None
        self._listener: socket.socket | None = None
        self._threads: list[threading.Thread] = []
        self._watchers: dict[WatchKey, WatcherService] = {}
        self._plan: dict | None = None
        self._status: dict | None = None
        self._failed = False
        self._retry_at = 0.0
        self._journal: EventJournal | None = None

    @property
    def listener_unavailable(self) -> bool:
        return self._listener is None

    @property
    def journal(self) -> EventJournal:
        assert self._journal is not None
        return self._journal

    def start(self, wait: bool = True) -> bool:
        if self._listener is not None:
            return self.ensure_awake()
        self._stop.clear()
        family = socket.AF_INET6 if ":" in BACKEND_HOST else socket.AF_INET
        server = socket.socket(family, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32":
                server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            server.bind((BACKEND_HOST, BACKEND_PORT))
            server.listen(128)
            server.settimeout(0.5)
            self._journal = EventJournal(data_dir())
        except Exception:
            server.close()
            log.exception("无法建立托盘监听服务")
            return False
        self._listener = server
        self._plan = None
        self.journal.put("watch", [])
        self.journal.put("watch_ready", [])
        self._threads = [threading.Thread(target=f, daemon=True, name=f.__name__)
                         for f in (self._accept, self._monitor, self._observe)]
        for t in self._threads:
            t.start()
        return self.ensure_awake()

    def ensure_awake(self) -> bool:
        with self._lock:
            self._activity = time.monotonic()
            return self._ensure()

    def _ensure(self) -> bool:
        if self._stop.is_set() or self._listener is None:
            return False
        if self._process is not None and self._process.poll() is None:
            return bool(self._port)
        if time.monotonic() < self._retry_at:
            return False
        self._port = 0
        env = os.environ.copy()
        self._generation = secrets.token_hex(16)
        env["LARKSYNC_MANAGED_WORKER"] = self._generation
        env["LARKSYNC_TRAY_PID"] = str(os.getpid())
        cmd = [sys.executable]
        if not getattr(sys, "frozen", False):
            cmd.append(str(PROJECT_ROOT / "apps/tray/launcher.py"))
        cmd.append("--backend")
        self.journal.put("resume", self._plan)
        self.journal.put("ready", None)
        self.journal.put("park", None)
        self.journal.put("stop", False)
        self._wake.clear()
        logs = data_dir() / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        try:
            with (logs / "backend-stderr.log").open("a", encoding="utf-8") as err:
                self._process = subprocess.Popen(
                    cmd, env=env, stdout=subprocess.DEVNULL, stderr=err,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            deadline = time.monotonic() + 30
            while self._process.poll() is None and time.monotonic() < deadline:
                ready = self.journal.get("ready")
                if ready and ready[0] == self._generation:
                    self._port = int(ready[1])
                    self._plan = None
                    self._activity = time.monotonic()
                    self._failed = False
                    return True
                if self._stop.wait(0.04):
                    return False
        except Exception:
            log.exception("无法启动同步工作进程")
        self._failed = True
        self._retry_at = time.monotonic() + 5
        return False

    def _accept(self) -> None:
        assert self._listener is not None
        listener = self._listener
        while not self._stop.is_set():
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._forward, args=(client,), daemon=True).start()

    def _forward(self, client: socket.socket) -> None:
        # 不解析或重放 HTTP。原始 Host、账号头、请求体和 WebSocket 升级原样交给后端。
        with client:
            # 端口探测通常不会发送数据，避免仅因探测启动整个后端。
            try:
                client.settimeout(10)
                if not client.recv(1, socket.MSG_PEEK):
                    return
                client.settimeout(None)
            except OSError:
                return
            with self._lock:
                if not self._ensure():
                    return
                self._clients += 1
                port = self._port
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as upstream:
                    upstream.settimeout(None)
                    readers = {client: upstream, upstream: client}
                    while readers and not self._stop.is_set():
                        for source in select.select(list(readers), [], [], 1.0)[0]:
                            data = source.recv(65536)
                            if data:
                                readers[source].sendall(data)
                            else:
                                readers.pop(source).shutdown(socket.SHUT_WR)
            except OSError:
                pass
            finally:
                with self._lock:
                    self._clients -= 1
                    self._activity = time.monotonic()

    def _record(self, key: WatchKey, event: FileChangeEvent) -> None:
        plan = self._plan
        if plan is not None:
            # 移入或移出排除范围的操作都交给原引擎，避免残留待上传源文件。
            if all(should_ignore_sync_path(
                task_root=key[2], path=Path(path),
                ignored_subpaths=plan.get("ignored", {}).get(key[1], ()),
                ignore_hidden_cache_paths=plan.get("ignore_hidden", False),
            ) for path in (event.src_path, event.dest_path) if path):
                return
        while not self._stop.is_set():
            try:
                if self.journal.record(key, event):
                    self._wake.set()
                return
            except Exception:
                self._failed = True
                log.exception("文件事件写入失败，将重试")
                self._stop.wait(0.25)

    def _observe(self) -> None:
        while not self._stop.is_set():
            try:
                desired = {tuple(key) for key in self.journal.get("watch", [])}
                for key, observer in list(self._watchers.items()):
                    observer.prune()
                    if key not in desired or not observer.is_running():
                        self._watchers.pop(key).stop()
                for key in desired - self._watchers.keys():
                    watcher = WatcherService(Path(key[2]), lambda event, k=key: self._record(k, event))
                    try:
                        watcher.start()
                    except OSError:
                        # 单个目录暂时离线不能阻断其余任务，也不能确认整组已就绪。
                        log.warning("目录不可用，监听待恢复: %s", key[1])
                        self._wake.set()
                        continue
                    self._watchers[key] = watcher
                if self.journal.get("watch_ready") != sorted(map(list, self._watchers)):
                    self.journal.put("watch_ready", sorted(self._watchers))
            except Exception:
                log.exception("托盘监听异常，保持同步后端运行")
                self.journal.put("watch_ready", [])
                self._wake.set()
                self._stop.wait(2)
            self._stop.wait(0.2)
        for watcher in self._watchers.values():
            watcher.stop()
        self._watchers.clear()

    def _monitor(self) -> None:
        while not self._stop.wait(0.2):
            try:
                with self._lock:
                    if self._stop.is_set():
                        return
                    if self._plan is not None and (self._process is None or self._process.poll() is not None):
                        if (self._wake.is_set() or time.time() >= self._plan["wake_at"]
                                or self.journal.batch(0, 1)):
                            self._ensure()
                    elif self._process is None or self._process.poll() is not None:
                        self._ensure()
                    elif not self._port:
                        ready = self.journal.get("ready")
                        if ready and ready[0] == self._generation:
                            self._port = int(ready[1])
                            self._plan = None
                            self._failed = False
                    elif self._clients or self.window_open():
                        self._activity = time.monotonic()
                    elif time.monotonic() - self._activity >= IDLE_SECONDS:
                        self._request_park()
            except Exception:
                log.exception("后台状态检查失败")
                self._stop.wait(1)

    def _request_park(self) -> None:
        # 持锁至后端明确拒绝或正常结束。此间新连接保留在原端口，不丢首个请求。
        assert self._process is not None
        self._activity = time.monotonic() - IDLE_SECONDS + 6
        if self._status and self._status.get("tasks_running"):
            return
        self._wake.clear()
        nonce = secrets.token_hex(12)
        self.journal.put("park", nonce)
        deadline = time.monotonic() + 1.5
        while self.journal.get("park") == nonce:
            if self._stop.wait(0.025) or time.monotonic() >= deadline:
                if self.journal.claim("park", nonce, None):
                    return
                break
        plan = self.journal.get("park")
        if isinstance(plan, dict):
            self._process.wait(timeout=15)
            self.journal.put("ready", None)
            self._port = 0
            if self._process.returncode == 0:
                self._plan = plan
                self._process = None

    def tray_status(self) -> dict | None:
        with self._lock:
            if self._plan is not None and self._process is None:
                return self._status
            if not self._port:
                return None
            conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=3)
            try:
                conn.request("GET", "/tray/status")
                resp = conn.getresponse()
                if resp.status == 200:
                    self._status = json.loads(resp.read())
                    return self._status
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                conn.close()
            return None

    def maybe_auto_restart(self) -> bool:
        return self._failed

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self._listener is None:
                return
            self._listener.close()
            self._listener = None
            self.journal.put("stop", True)
            if self._process is not None:
                try:
                    self._process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    self._process.terminate()
                    self._process.wait(timeout=5)
                self._process = None
            self._port = 0
        for thread in self._threads:
            thread.join(timeout=5)
        self.journal.close()
        self._journal = None

    def stop_for_update(self) -> bool:
        self.stop()
        return True
