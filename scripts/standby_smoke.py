"""Windows 合成待机测试。只操作新建的临时目录和被测子进程，不访问飞书。"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/backend"))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def seed(root: Path, *, large: bool, timer: bool) -> str:
    from loguru import logger
    from src.core.config import ConfigManager
    from src.db.models import LEGACY_ACCOUNT_ID
    from src.db.session import dispose_engines, init_db
    from src.services.sync_task_service import SyncTaskService
    from src.services.sync_link_service import SyncLinkService
    from src.services.sync_schedule_checkpoint_service import SyncScheduleCheckpointService

    logger.remove()
    cfg = ConfigManager.get().config
    assert cfg.database_url == "sqlite+aiosqlite:///" + (root / "larksync.db").as_posix()
    assert not cfg.cloud_access_allowed
    await init_db()
    service = SyncTaskService(owner_open_id=None, account_id=LEGACY_ACCOUNT_ID)
    ids = []
    for i in range(9):
        path = root / f"watch{i}"
        path.mkdir()
        task = await service.create_task(
            name=f"Test{i}", local_path=str(path), cloud_folder_token=f"sample{i}",
            base_path=None, sync_mode="bidirectional" if i < 5 else "download_only",
            delete_policy="off",
        )
        ids.append(task.id)
        await SyncScheduleCheckpointService().mark_attempt(task.id, "download", time.time())
    await SyncLinkService().upsert_link(
        str(root / "watch0" / "event.txt"), "simulated", "file", ids[0],
        local_hash=hashlib.sha256(b"match").hexdigest(), local_size=5, local_mtime=1700000000.0,
    )
    await dispose_engines()
    for i in range(10000):
        (root / f"watch{i % 9}" / f"existing-{i}.md").touch()
    if large:
        db = sqlite3.connect(root / "larksync.db")
        try:
            db.executemany("""INSERT INTO sync_links
                (account_id,local_path,cloud_token,cloud_type,task_id,updated_at,cloud_mtime,local_size,local_mtime)
                VALUES(?,?,?,?,?,?,?,?,?)""", (
                (LEGACY_ACCOUNT_ID, str(root / "watch0" / f"linked-{i}.md"), f"sample-{i}",
                 "file", ids[0], 1700000000, 1700000000, 128, 1700000000) for i in range(34089)
            ))
            db.commit()
        finally:
            db.close()
    if timer:
        # 仅移动合成检查点，仍使用真实的 2 小时配置和调度器。
        await SyncScheduleCheckpointService().mark_attempt(ids[0], "download", time.time() - 7200 + 65)
        await dispose_engines()
    return ids[0]


def memory_mib(proc: subprocess.Popen) -> tuple[float, float, float]:
    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                    ("sizes", ctypes.c_size_t * 11)]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    ok = ctypes.windll.kernel32.K32GetProcessMemoryInfo(
        ctypes.c_void_p(int(proc._handle)), ctypes.byref(counters), counters.cb,
    )
    assert ok and counters.sizes[9] > 0, "Windows 无法读取专用工作集"
    return tuple(counters.sizes[index] / 1048576 for index in (9, 8, 1))


def check_window(binary: Path, root: Path, port: int) -> None:
    result = root / "webview-smoke.json"
    subprocess.run([str(binary), "--desktop-window", "--url", f"http://127.0.0.1:{port}/",
                    "--smoke-result", str(result)], cwd=root, timeout=45, check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    state = json.loads(result.read_text(encoding="utf8"))
    assert state.get("ok"), state
    print("原生窗口首屏通过并已自行关窗", flush=True)


async def seed_cli_account(root: Path) -> None:
    """未登录的首屏验证结束后，为原生 CLI 的账号归属检查登记一条无凭据测试记录。"""
    from src.core.config import ConfigManager
    from src.db.models import Account, LEGACY_ACCOUNT_ID
    from src.db.session import dispose_engines, get_session_maker
    config = ConfigManager.get().config
    assert not config.cloud_access_allowed
    assert config.database_url == "sqlite+aiosqlite:///" + (root / "larksync.db").as_posix()
    try:
        async with get_session_maker()() as session:
            session.add(Account(id=LEGACY_ACCOUNT_ID, app_profile_id="standby-synthetic",
                                open_id="synthetic", tenant_metadata_updated_at=time.time(),
                                created_at=time.time(), updated_at=time.time()))
            await session.commit()
    finally:
        await dispose_engines()


def check_cli(binary: Path, root: Path, port: int) -> None:
    from src.db.models import LEGACY_ACCOUNT_ID
    cli = binary.with_name("LarkSyncCLI.exe")
    proc = subprocess.run([str(cli), "--account-id", LEGACY_ACCOUNT_ID, "--base-url",
                           f"http://127.0.0.1:{port}", "check"], cwd=root, capture_output=True,
                          timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode:
        code = json.loads(proc.stdout).get("error_code") if proc.stdout else proc.returncode
        raise AssertionError(f"CLI 检查失败 {code}")
    status = json.loads(proc.stdout)["result"]
    assert status["health"]["ok"] and status["tasks"]["count"] == 9
    assert not status["token_present"]
    print("原生 CLI 检查通过", flush=True)


def check_websocket(root: Path, port: int) -> None:
    from websockets.sync.client import connect

    def post(action, data):
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            client.request("POST", f"/watcher/{action}", json.dumps(data),
                           {"Content-Type": "application/json"})
            response = client.getresponse()
            assert response.status == 200, response.status
            response.read()
        finally:
            client.close()

    path = root / "diagnostics"
    path.mkdir()
    post("start", {"path": str(path)})
    try:
        with connect(f"ws://127.0.0.1:{port}/ws/events", open_timeout=10) as ws:
            target = path / "websocket.txt"
            target.write_text("ok", encoding="utf8")
            for _ in range(10):
                if json.loads(ws.recv(timeout=5)).get("src_path") == str(target):
                    break
            else:
                raise AssertionError("未收到测试文件事件")
    finally:
        post("stop", {})
    print("原端口 HTTP 和 WebSocket 事件通过", flush=True)


def run(root: Path, binary: Path, *, window: bool, long_idle: bool, large: bool, timer: bool) -> dict:
    port, lock = free_port(), free_port()
    assert lock != port and not {port, lock}.intersection({18765, 8000, 48901})
    for k in list(os.environ):
        if k.startswith("LARKSYNC_"):
            del os.environ[k]
    os.environ.update(
        LARKSYNC_CONFIG=str(root / "config.json"), LARKSYNC_DATA_DIR=str(root),
        LARKSYNC_RUNTIME_PROFILE="synthetic_test", LARKSYNC_TOKEN_STORE="file",
        LARKSYNC_TOKEN_FILE=str(root / "test.bin"), LARKSYNC_AUTO_UPDATE_ENABLED="false",
        LARKSYNC_BACKEND_PORT=str(port), LARKSYNC_BACKEND_BIND_HOST="127.0.0.1",
        LARKSYNC_LOCK_PORT=str(lock), LARKSYNC_DEVICE_ID="standby-smoke",
        LARKSYNC_UPLOAD_INTERVAL_SECONDS="60", LARKSYNC_DOWNLOAD_INTERVAL_VALUE="2",
        LARKSYNC_DOWNLOAD_INTERVAL_UNIT="hours", APPDATA=str(root / "roaming"),
        LOCALAPPDATA=str(root / "local"), WEBVIEW2_USER_DATA_FOLDER=str(root / "webview"),
    )
    task_id = asyncio.run(seed(root, large=large, timer=timer))
    p = subprocess.Popen([str(binary), "--standby-smoke"], cwd=root,
                         creationflags=subprocess.CREATE_NO_WINDOW)

    def wait(predicate, timeout: float) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            assert p.poll() is None, f"测试实例意外退出 {p.returncode}"
            if predicate():
                return
            time.sleep(0.2)
        raise AssertionError(f"等待超时 {timeout}s")

    def status():
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
        try:
            client.request("GET", "/system/desktop/status")
            response = client.getresponse()
            assert response.status == 200
            d = json.loads(response.read())
            assert d["runtime"]["profile"] == "synthetic_test"
            assert Path(d["runtime"]["data_dir"]) == root
            assert d["tasks"]["enabled"] == 9
            return d
        finally:
            client.close()

    def query(path, sql, args=()):
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            row = conn.execute(sql, args).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    journal = root / "runtime/standby.sqlite3"

    def control(name):
        value = query(journal, "SELECT value FROM control WHERE name=?", (name,))
        return json.loads(value) if value else None

    def sleeping():
        return isinstance(control("park"), dict) and control("ready") is None

    try:
        wait(lambda: journal.exists() and control("ready"), 35)
        meta = status()
        assert len(control("watch_ready")) == 5
        if window:
            check_window(binary, root, port)
            asyncio.run(seed_cli_account(root))
            check_cli(binary, root, port)
        check_websocket(root, port)
        start = time.monotonic()
        wait(sleeping, 60)
        delay = time.monotonic() - start
        print(f"休眠 {delay:.2f}s", flush=True)
        samples = []
        for _ in range(10 if timer else (68 if long_idle else 20)):
            assert sleeping()
            private, commit, working = memory_mib(p)
            samples.append(private)
            time.sleep(1)
        p95 = sorted(samples)[int(0.95 * len(samples)) - 1]
        assert max(samples) < 30, samples
        plan = control("park")
        if timer:
            due = plan["deadlines"]["download"][task_id]
            assert 7.99 < due - plan["wake_at"] < 8.01
            wait(lambda: control("ready"), 60)
            lead = due - time.time()
            assert 0 < lead <= 8
            sql = """SELECT started_at FROM sync_task_check_states
                     WHERE task_id=? AND direction='download'"""
            wait(lambda: query(root / "larksync.db", sql, (task_id,)), 12)
            started = query(root / "larksync.db", sql, (task_id,))
            assert -0.1 < started - due < 1.5, (started, due)
            print(f"下载到期前就绪 {lead:.3f}s，实际开始偏差 {started - due:.3f}s", flush=True)
            # 检查状态的 change_count 包含失败计数。用实际错误和完成时间核验失败。
            error_sql = """SELECT last_error FROM sync_task_check_states
                           WHERE task_id=? AND direction='download' AND finished_at IS NOT NULL"""
            wait(lambda: query(root / "larksync.db", error_sql, (task_id,)), 60)
            error = query(root / "larksync.db", error_sql, (task_id,))
            assert "禁止访问飞书云端" in error, error
            assert query(root / "larksync.db", "SELECT count(*) FROM sync_tombstones") == 0
            wait(sleeping, 45)
            return dict(timer=True, warm_before_s=round(lead, 3), download_lag_s=round(started - due, 3),
                        synthetic_cloud_denied=True, after_mib=round(memory_mib(p)[0], 2))
        due = plan["deadlines"]["upload"][task_id]
        while due <= time.time() + 8:
            due += 60
        wait(lambda: time.time() >= due - 8, 61)
        path = root / "watch0/event.txt"
        path.write_bytes(b"match")
        os.utime(path, (1700000000, 1700000000))
        wait(lambda: control("ready"), 7)
        assert query(journal, "SELECT count(*) FROM events")
        wait(lambda: query(journal, "SELECT count(*) FROM events") == 0, 12)
        latest = query(root / "larksync.db", """SELECT finished_at FROM sync_task_check_states
                       WHERE task_id=? AND direction='upload'""", (task_id,))
        assert -0.1 < latest - due < 1.5, (latest, due)
        assert not query(root / "larksync.db", "SELECT count(*) FROM sync_runs")
        wait(sleeping, 45)
        time.sleep(1)
        after, _, _ = memory_mib(p)
        assert after < 30
        requested = time.monotonic()
        status()
        latency = time.monotonic() - requested
        if window:
            check_cli(binary, root, port)
        return dict(version=meta["update"]["current_version"], enabled=9, watchers=5,
                    samples=len(samples), window=window, websocket=True, mappings=34090 if large else 1,
                    commit_mib=round(commit, 2), working_set_mib=round(working, 2),
                    standby_s=round(delay, 2), p95_mib=round(p95, 2),
                    max_mib=round(max(samples), 2), after_mib=round(after, 2),
                    upload_lag_s=round(latest - due, 3),
                    api_wake_s=round(latency, 3))
    finally:
        (root / "smoke-finished").touch()
        p.wait(timeout=25)
        for log in (root / "logs").glob("*.log"):
            lines = log.read_text(encoding="utf8", errors="replace").splitlines()
            if lines:
                print(log.name, *lines[-6:], sep="\n")
        assert p.returncode == 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--window", action="store_true", help="验证已打包的原生窗口和关窗")
    parser.add_argument("--long-idle", action="store_true", help="跨过一个完整的无变化上传周期")
    parser.add_argument("--large", action="store_true", help="建立 34,090 条合成映射")
    parser.add_argument("--timer", action="store_true", help="校验到期预热和禁止联网时的失败保护")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="larksync-smoke-") as directory:
        print(json.dumps(run(Path(directory).resolve(), args.binary.resolve(),
                             window=args.window, long_idle=args.long_idle, large=args.large, timer=args.timer)))
