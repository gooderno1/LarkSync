"""托盘与后台共用的本地事务队列。此模块不能依赖 Web、ORM 或账号服务。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from src.core.file_watch import FileChangeEvent, recheck_muted_file

WatchKey = tuple[str, str, str]  # account_id, task_id, local_path
PREWARM_SECONDS = 8.0
IDLE_SECONDS = 25.0


class EventJournal:
    """跨进程只传监听范围和文件事件，不搬运账号凭据。"""

    def __init__(self, root: Path) -> None:
        directory = root / "runtime"
        directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(directory / "standby.sqlite3", timeout=5,
                                  check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            PRAGMA cache_size=-384;
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS event_scope ON events(scope,seq);
            CREATE TABLE IF NOT EXISTS muted (
                scope TEXT NOT NULL, path TEXT NOT NULL, until REAL NOT NULL,
                PRIMARY KEY(scope,path)
            );
            CREATE INDEX IF NOT EXISTS mute_expiry ON muted(until);
            CREATE TABLE IF NOT EXISTS control (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        self._next_cleanup = 0.0

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def put(self, name: str, value: Any) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO control VALUES(?,?)", (name, json.dumps(value)))

    def get(self, name: str, default: Any = None) -> Any:
        with self.lock:
            row = self.db.execute("SELECT value FROM control WHERE name=?", (name,)).fetchone()
            return default if row is None else json.loads(row[0])

    def claim(self, name: str, expected: str, value: Any) -> bool:
        """超时取消与后端同意休眠只能有一个成功。"""
        with self.lock, self.db:
            return self.db.execute(
                "UPDATE control SET value=? WHERE name=? AND value=?",
                (json.dumps(value), name, json.dumps(expected)),
            ).rowcount == 1

    def mute(self, key: WatchKey, path: str, seconds: float) -> None:
        now = time.time()
        with self.lock, self.db:
            if now >= self._next_cleanup:
                self.db.execute("DELETE FROM muted WHERE until<?", (now,))
                self._next_cleanup = now + 5
            self.db.execute("INSERT OR REPLACE INTO muted VALUES(?,?,?)",
                            (json.dumps(key), os.path.normcase(path), now + seconds))

    def record(self, key: WatchKey, event: FileChangeEvent) -> bool:
        scope = json.dumps(key)
        with self.lock, self.db:
            for path in (event.src_path, event.dest_path):
                if path and self.db.execute(
                    "SELECT 1 FROM muted WHERE scope=? AND path=? AND until>=?",
                    (scope, os.path.normcase(path), event.timestamp),
                ).fetchone() and not recheck_muted_file(event):
                    return False
            self.db.execute("INSERT INTO events(scope,payload) VALUES(?,?)",
                            (scope, json.dumps(vars(event))))
            return True

    def batch(self, after: int, limit: int = 128) -> list[tuple[int, WatchKey, FileChangeEvent]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT seq,scope,payload FROM events WHERE seq>? ORDER BY seq LIMIT ?",
                (after, limit),
            ).fetchall()
        return [(seq, tuple(json.loads(scope)), FileChangeEvent(**json.loads(payload)))
                for seq, scope, payload in rows]

    def ack(self, key: WatchKey, through: int) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM events WHERE scope=? AND seq<=?",
                            (json.dumps(key), through))
