"""仅 Windows 桌面托盘启动的工作进程启用。业务判断仍由同步引擎完成。"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import uvicorn
from loguru import logger
from sqlalchemy import select

from src.core.config import ConfigManager, SyncIntervalUnit
from src.core.paths import data_dir
from src.core.standby import EventJournal, PREWARM_SECONDS, WatchKey
from src.db.models import SyncLink, SyncTombstone
from src.db.session import get_session_maker
from src.services.sync_runner_state import SyncFileEvent, SyncTaskStatus
from src.services.sync_runtime import SyncRuntime
from src.services.sync_scheduler import SyncScheduler, _interval_to_seconds, advance_idle_upload
from src.services.sync_task_service import SyncTaskItem


class TrayWatch:
    """文件系统观察者由托盘持有，工作进程同步登记写回静默期。"""

    def __init__(self, journal: EventJournal, key: WatchKey) -> None:
        self.journal = journal
        self.key = key

    def silence(self, path: Path, ttl_seconds: float | None = None) -> None:
        self.journal.mute(self.key, str(path), 5.0 if ttl_seconds is None else ttl_seconds)

    def stop(self) -> None:
        # 由下一次完整的监听范围发布来撤销，休眠期间必须继续监听。
        pass


class DesktopStandby:
    def __init__(self, app: Any, journal: EventJournal) -> None:
        self.app = app
        self.journal = journal
        self.runner = app.state.sync_runner
        self.scheduler: SyncScheduler = app.state.sync_scheduler
        self.cursor = 0
        self.unconfirmed: dict[WatchKey, int] = {}
        self._lock = asyncio.Lock()
        self._watch_keys: list[WatchKey] | None = None
        self._pump: asyncio.Task | None = None
        self._closing = False
        self._restored = journal.get("resume")

    def watcher(self, task: SyncTaskItem) -> TrayWatch:
        return TrayWatch(self.journal, (task.account_id, task.id, task.local_path))

    def publish_watches(self) -> list[WatchKey]:
        keys = sorted(w.key for w in self.runner._watchers.values() if isinstance(w, TrayWatch))
        if keys != self._watch_keys:
            self.journal.put("watch", keys)
            self._watch_keys = keys
        return keys

    async def prepare(self) -> None:
        self.runner.desktop_standby = self
        if not self._restored:
            return
        self._restore_statuses()
        if "downloaded_version" in self._restored:
            self.app.state.update_scheduler._last_auto_download_version = self._restored["downloaded_version"]
        self.runner._initial_upload_scanned.update(self._restored["scanned"])
        deadlines = self._restored["deadlines"]
        # 冷启动耗时不计入可跳过的时间，任何已记录事件都保留原来的检查机会。
        pending = self.journal.batch(0, 1)
        cutoff = min(time.time(), pending[0][2].timestamp) if pending else time.time()
        interval = self._restored["interval"]
        if interval:
            for task_id, due in deadlines["upload"].items():
                if task_id in self._restored["must_run"]:
                    continue
                target, skipped = advance_idle_upload(due, interval, cutoff)
                if skipped:
                    deadlines["upload"][task_id] = target
                    await self.scheduler.record_idle_checks(task_id, target - interval, skipped)
        self.scheduler.restore_deadlines(deadlines)

    async def start(self) -> None:
        keys = self.publish_watches()
        for _ in range(100):
            if self.journal.get("watch_ready", []) == list(map(list, keys)):
                break
            await asyncio.sleep(0.05)
        else:
            logger.warning("等待托盘确认目录监听超时，禁止自动休眠")
        await self.drain()
        self._pump = asyncio.create_task(self._run(), name="desktop-event-pump")

    async def stop(self) -> None:
        self._closing = True
        if self._pump:
            await self._pump

    async def _run(self) -> None:
        while not self._closing:
            try:
                self.publish_watches()
                await self.drain()
            except Exception:
                logger.exception("托盘事件尚未确认，稍后重试")
                await asyncio.sleep(0.5)
            await asyncio.sleep(0.1)

    async def drain(self) -> None:
        async with self._lock:
            while not self._closing:
                batch = self.journal.batch(self.cursor)
                for seq, key, event in batch:
                    _, task_id, _ = key
                    watcher = self.runner._watchers.get(task_id)
                    task = self.runner._task_meta.get(task_id)
                    if task and isinstance(watcher, TrayWatch) and watcher.key == key:
                        await self.runner._handle_local_event_in_account(task, event)
                    self.unconfirmed[key] = seq
                    self.cursor = seq
                self._ack_finished()
                if len(batch) < 128:
                    break
                await asyncio.sleep(0)

    def _ack_finished(self) -> None:
        for key, seq in list(self.unconfirmed.items()):
            task_id = key[1]
            if (task_id in self.runner._running_tasks or self.runner._pending_uploads.get(task_id)
                    or task_id in self.runner._recheck_deletes
                    or ("upload", task_id) in self.scheduler.busy_slots):
                continue
            self.journal.ack(key, seq)
            del self.unconfirmed[key]

    def _save_statuses(self) -> None:
        snapshots = {}
        for task_id, status in self.runner.list_statuses().items():
            snapshot = {**vars(status), "last_files": [asdict(item) for item in status.last_files],
                        "runtime": vars(status.runtime) if status.runtime else None}
            snapshots[task_id] = snapshot
        self.journal.put("statuses", snapshots)

    def _restore_statuses(self) -> None:
        for task_id, item in self.journal.get("statuses", {}).items():
            item["last_files"] = [SyncFileEvent(**e) for e in item["last_files"]]
            if item["runtime"]:
                runtime = SyncRuntime()
                for attr in vars(runtime):
                    if attr in item["runtime"]:
                        setattr(runtime, attr, item["runtime"][attr])
                item["runtime"] = runtime
            self.runner._statuses[task_id] = SyncTaskStatus(**item)

    def busy(self) -> bool:
        from src.api.accounts import auth_sessions
        from src.api.auth import state_store
        r = self.runner
        now = time.time()
        return bool(
            self._closing or self._lock.locked() or self.unconfirmed
            or self.journal.batch(0, 1) or any(r._pending_uploads.values())
            or r._running_tasks or r._pending_restarts or r._uploading_paths
            or bool(r._startup_audits) or bool(r._scheduled_jobs) or bool(r._recheck_deletes)
            or any(not t.done() for t in r._tasks.values())
            or any(s.is_running for s in r.list_statuses().values())
            or self.app.state.watcher_manager.status()["running"]
            or not self.app.state.tenant_backfill.done()
            or self.app.state.maintenance_busy
            or self.app.state.log_maintenance_service.busy
            or any(t > now for t in state_store._states.values())
            or any(s.expires_at > now and not s.terminal_result for s in auth_sessions._sessions.values())
            or self.app.state.update_scheduler.service._download_lock.locked()
            or self.app.state.update_scheduler.service.load_cached_status().phase
            in {"checking", "downloading", "verifying"}
            or self.journal.get("watch_ready") != list(map(list, self.publish_watches()))
        )

    async def park(self, nonce: str) -> bool:
        if self.busy() or self.scheduler.idle_deadlines() is None:
            return False
        await self.runner._flush_pending_events_now()
        async with get_session_maker()() as session:
            pending = set((await session.scalars(
                select(SyncTombstone.task_id).where(SyncTombstone.status.in_(("pending", "failed"))).distinct()
            )).all())
            pending.update((await session.scalars(
                select(SyncLink.task_id).where(SyncLink.review_pending.is_(True)).distinct()
            )).all())
        # 最后一次检查与让出调度权之间不允许 await。
        deadlines = self.scheduler.idle_deadlines()
        if self.busy() or deadlines is None:
            return False
        snapshot = self.scheduler._snapshot()
        daily = snapshot.upload_interval_unit is SyncIntervalUnit.days
        interval = 0 if daily else _interval_to_seconds(
            snapshot.upload_interval_value, snapshot.upload_interval_unit)
        scanned = self.runner._initial_upload_scanned
        must_run = [k for k in deadlines["upload"] if daily or k not in scanned or k in pending]
        due = [*deadlines["download"].values(), *(deadlines["upload"][k] for k in must_run)]
        now = time.time()
        # 即使没有同步任务也要定时执行维护和检查更新。
        due.append(now + 900)
        config = ConfigManager.get().config
        if config.auto_update_enabled:
            due.append(max(now + 60, config.last_update_check + config.update_check_interval_hours * 3600))
        wake_at = min(due) - PREWARM_SECONDS
        if wake_at <= now + 3:
            return False
        self._save_statuses()
        plan = {"wake_at": wake_at, "deadlines": deadlines, "scanned": list(scanned),
                "interval": interval, "must_run": must_run,
                "downloaded_version": self.app.state.update_scheduler._last_auto_download_version,
                "ignore_hidden": config.ignore_hidden_cache_paths,
                "ignored": {k: t.ignored_subpaths for k, t in self.runner._task_meta.items()
                            if t.ignored_subpaths}}
        if not self.journal.claim("park", nonce, plan):
            return False
        self._closing = True
        self.scheduler._stop_event.set()
        return True


def serve_worker(app: Any) -> None:
    # 使用进程句柄区分托盘退出和系统睡眠。防止异常退出后遗留第二个调度器。
    parent = None
    if sys.platform == "win32":
        import _winapi
        parent = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, int(os.environ["LARKSYNC_TRAY_PID"]))
    journal = EventJournal(data_dir())
    standby = DesktopStandby(app, journal)
    app.state.desktop_standby = standby

    class WorkerServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            if self.started:
                journal.put("ready", [os.environ["LARKSYNC_MANAGED_WORKER"], self.servers[0].sockets[0].getsockname()[1]])

        async def on_tick(self, counter: int) -> bool:
            if parent is not None and _winapi.WaitForSingleObject(parent, 0) == _winapi.WAIT_OBJECT_0:
                return True
            if await super().on_tick(counter) or journal.get("stop"):
                return True
            nonce = journal.get("park")
            if not isinstance(nonce, str):
                return False
            try:
                if not self.server_state.tasks and not self.server_state.connections:
                    if await standby.park(nonce):
                        return True
            except Exception:
                logger.exception("未满足休眠条件，继续运行")
            journal.claim("park", nonce, None)
            return False

    try:
        WorkerServer(uvicorn.Config(
            app, host="127.0.0.1", port=0, log_config=None, log_level="warning", access_log=False,
        )).run()
    finally:
        journal.close()
        if parent is not None:
            _winapi.CloseHandle(parent)
