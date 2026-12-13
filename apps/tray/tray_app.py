"""
LarkSync 系统托盘应用 — 主入口

功能：
- 启动/管理后端 FastAPI 服务
- 系统托盘图标（状态可视化）
- 右键菜单（打开应用/立即同步/活动与问题/设置/退出）
- 状态轮询 + 图标动态切换
- 系统通知（冲突/错误）
- --dev 模式：同时启动 Vite 前端热重载 + uvicorn --reload
"""

from __future__ import annotations

import atexit
import importlib
import sys
import os
import re
import signal
import socket
import subprocess
import threading
import time
import webbrowser
import json
import argparse
from pathlib import Path
from typing import Any, Callable

# 确保项目根目录在 sys.path 中
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_THIS_DIR))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
_BACKEND_ROOT = os.path.join(_PROJECT_ROOT, "apps", "backend")
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from apps.tray.config import (
    BACKEND_HOST,
    BACKEND_URL,
    STATUS_POLL_INTERVAL,
    TRAY_STATUS_URL,
    FRONTEND_DIR,
    VITE_DEV_PORT,
    VITE_DEV_URL,
    DEFAULT_BACKEND_PORT,
    RESERVED_PRODUCTION_BACKEND_PORTS,
    get_dashboard_url,
    get_settings_url,
    get_logs_url,
    _is_port_active,
)
from apps.tray.desktop_window import (
    DEFAULT_MIN_HEIGHT,
    DEFAULT_MIN_WIDTH,
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    DesktopWindowLaunchResult,
    DesktopWindowControlServer,
    desktop_window_control_file,
    grant_desktop_window_foreground_permission,
    open_browser_dashboard,
    open_desktop_window,
    send_desktop_window_command,
)
from apps.tray.icon_generator import generate_icons, get_icon_path, get_macos_icon_path
from apps.tray.autostart import (
    disable_autostart,
    enable_autostart,
    is_autostart_enabled,
    repair_autostart_if_needed,
)
from apps.tray import notifier
from apps.tray import windows_install_helper
from src.core.paths import update_data_dir, update_logs_dir
from src.core.installer_version import extract_installer_version as _extract_release_installer_version


def _sanitize_runtime_pythonpath() -> None:
    """清理与当前解释器版本不兼容的 PYTHONPATH/site-packages，避免托盘依赖导入失败。"""
    raw_pythonpath = os.getenv("PYTHONPATH")
    if not raw_pythonpath:
        return

    current_tag = f"{sys.version_info.major}{sys.version_info.minor}"

    def _is_mismatched_site_packages(entry: str) -> bool:
        normalized = entry.replace("\\", "/").lower()
        version_tags = re.findall(r"python(\d{2,3})", normalized)
        has_mismatch = bool(version_tags) and any(tag != current_tag for tag in version_tags)
        return has_mismatch and "site-packages" in normalized

    env_entries = [part.strip() for part in raw_pythonpath.split(os.pathsep) if part.strip()]
    kept_env_entries = [part for part in env_entries if not _is_mismatched_site_packages(part)]
    if kept_env_entries != env_entries:
        if kept_env_entries:
            os.environ["PYTHONPATH"] = os.pathsep.join(kept_env_entries)
        else:
            os.environ.pop("PYTHONPATH", None)
        print("警告：检测到不兼容 PYTHONPATH，已为托盘进程自动过滤。")

    cleaned_sys_path: list[str] = []
    for entry in sys.path:
        if not isinstance(entry, str) or not entry.strip():
            cleaned_sys_path.append(entry)
            continue
        if _is_mismatched_site_packages(entry):
            continue
        cleaned_sys_path.append(entry)
    sys.path[:] = cleaned_sys_path


_sanitize_runtime_pythonpath()

# ---- 延迟导入 pystray / PIL（可能未安装） ----
_TRAY_IMPORT_ERROR: str | None = None
try:
    import pystray
    HAS_TRAY = True
except Exception as exc:
    _TRAY_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
    HAS_TRAY = False


_LOCK_SOCKET: socket.socket | None = None
_INSTALL_REQUEST_MIN_AGE_SECONDS = 2.0
_INSTALL_HANDOFF_TIMEOUT_SECONDS = 15.0
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-dev\.(\d+))?$")


def _data_dir() -> Path:
    env_dir = os.getenv("LARKSYNC_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    root = Path(_PROJECT_ROOT)
    if (root / "apps").exists() and (root / "data").exists():
        return root / "data"
    if sys.platform == "win32":
        base = os.getenv("APPDATA")
        if not base:
            base = str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "LarkSync"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "LarkSync"
    base = os.getenv("XDG_DATA_HOME")
    if not base:
        base = str(Path.home() / ".local" / "share")
    return Path(base) / "LarkSync"


def _install_request_path() -> Path:
    return update_data_dir() / "install-request.json"


def _install_handoff_path() -> Path:
    return update_data_dir() / "install-handoff.json"


def _load_install_request() -> dict[str, str | float | bool] | None:
    path = _install_request_path()
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    installer_path = str(payload.get("installer_path", "")).strip()
    if not installer_path:
        return None
    created_at_raw = payload.get("created_at")
    try:
        created_at = float(created_at_raw) if created_at_raw is not None else 0.0
    except (TypeError, ValueError):
        created_at = 0.0
    silent = bool(payload.get("silent", False))
    restart_path = str(payload.get("restart_path", "")).strip()
    return {
        "request_id": str(payload.get("request_id", "")).strip(),
        "installer_path": installer_path,
        "created_at": created_at,
        "silent": silent,
        "restart_path": restart_path,
    }


def _clear_install_request() -> None:
    _install_request_path().unlink(missing_ok=True)


def _clear_install_handoff() -> None:
    _install_handoff_path().unlink(missing_ok=True)


def _append_install_launch_log(message: str) -> None:
    try:
        log_path = update_logs_dir() / "update-install.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        with log_path.open("a", encoding="utf-8", errors="ignore") as file:
            file.write(f"[{timestamp}] {message}\n")
    except Exception:
        pass


def _parse_version_key(value: str | None) -> tuple[int, int, int, int] | None:
    if not value:
        return None
    match = _VERSION_RE.match(str(value).strip())
    if not match:
        return None
    major, minor, patch, dev = match.groups()
    dev_value = int(dev) if dev is not None else 10_000_000
    return int(major), int(minor), int(patch), dev_value


def _read_current_app_version() -> str | None:
    pyproject_path = Path(_BACKEND_ROOT) / "pyproject.toml"
    if not pyproject_path.is_file():
        return None
    try:
        content = pyproject_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', content)
    if not match:
        return None
    return match.group(1).strip()


def _extract_installer_version(installer_path: str) -> str | None:
    return _extract_release_installer_version(installer_path)


def _install_launch_notice() -> str:
    if sys.platform == "darwin":
        return "LarkSync 将退出并打开安装包，请完成安装后手动重新打开应用。"
    return "LarkSync 将退出并执行更新安装，完成后会自动重新启动。"


def _install_request_is_stale(installer_path: str) -> bool:
    current_version = _parse_version_key(_read_current_app_version())
    installer_version = _parse_version_key(_extract_installer_version(installer_path))
    if current_version is None or installer_version is None:
        return False
    return installer_version <= current_version


def _read_install_handoff() -> dict[str, Any] | None:
    path = _install_handoff_path()
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _wait_for_install_handoff(
    request_id: str,
    *,
    timeout: float = _INSTALL_HANDOFF_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    if not request_id:
        return None
    deadline = time.time() + max(timeout, 0.1)
    while time.time() < deadline:
        payload = _read_install_handoff()
        if payload and str(payload.get("request_id", "")).strip() == request_id:
            return payload
        time.sleep(0.2)
    return None


def _wait_for_ready_install_handoff(
    request_id: str,
    *,
    timeout: float = _INSTALL_HANDOFF_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """等待真正可用的静默安装回执，跳过 bootstrap 的暂存阶段。"""
    if not request_id:
        return None
    deadline = time.time() + max(timeout, 0.1)
    latest: dict[str, Any] | None = None
    while time.time() < deadline:
        payload = _read_install_handoff()
        if payload and str(payload.get("request_id", "")).strip() == request_id:
            latest = payload
            stage = str(payload.get("stage") or "").strip()
            if stage == "bootstrap_started":
                time.sleep(0.2)
                continue
            return payload
        time.sleep(0.2)
    return latest


def _resolve_powershell_executable() -> str:
    if sys.platform != "win32":
        return "powershell"
    system_root = os.getenv("SystemRoot", r"C:\Windows")
    candidates = [
        Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
        Path(system_root) / "Sysnative" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return "powershell"


def _hidden_helper_creationflags() -> int:
    return windows_install_helper.hidden_helper_creationflags(subprocess)


def _hidden_helper_creationflag_attempts() -> list[int]:
    return windows_install_helper.hidden_helper_creationflag_attempts(
        _hidden_helper_creationflags(),
        getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0),
    )


def _is_retryable_hidden_helper_launch_error(exc: OSError) -> bool:
    return windows_install_helper.is_retryable_hidden_helper_launch_error(exc)


def _launch_hidden_helper_process(
    command: list[str],
    *,
    close_fds: bool = True,
    on_fallback: Callable[[str], None] | None = None,
) -> tuple[subprocess.Popen[Any], int]:
    return windows_install_helper.launch_hidden_helper_process(
        command,
        subprocess_module=subprocess,
        creationflag_attempts=_hidden_helper_creationflag_attempts(),
        close_fds=close_fds,
        on_fallback=on_fallback,
        is_retryable_error=_is_retryable_hidden_helper_launch_error,
    )


def _build_windows_powershell_command(script: str) -> list[str]:
    return windows_install_helper.build_windows_powershell_command(
        _resolve_powershell_executable(),
        script,
    )


def _build_windows_powershell_file_command(script_path: Path) -> list[str]:
    return windows_install_helper.build_windows_powershell_file_command(
        _resolve_powershell_executable(),
        script_path,
    )


def _install_script_dir() -> Path:
    return update_data_dir() / "install-scripts"


def _install_script_stem(path: Path, request_id: str) -> str:
    return windows_install_helper.install_script_stem(path, request_id)


def _write_powershell_script(path: Path, content: str) -> None:
    """使用 Windows PowerShell 5.1 可稳定识别的编码写入脚本。"""
    windows_install_helper.write_powershell_script(path, content, is_windows=sys.platform == "win32")


def _build_windows_installer_worker_script(
    path: Path,
    *,
    silent: bool = False,
    restart_path: Path | None = None,
    log_path: Path | None = None,
    handoff_path: Path | None = None,
    request_id: str = "",
) -> str:
    return windows_install_helper.build_windows_installer_worker_script(
        path,
        silent=silent,
        restart_path=restart_path,
        log_path=log_path,
        handoff_path=handoff_path,
        request_id=request_id,
    )


def _build_windows_installer_launch_command(
    path: Path,
    *,
    silent: bool = False,
    restart_path: Path | None = None,
    log_path: Path | None = None,
    handoff_path: Path | None = None,
    request_id: str = "",
) -> list[str]:
    return _build_windows_powershell_command(
        _build_windows_installer_worker_script(
            path,
            silent=silent,
            restart_path=restart_path,
            log_path=log_path,
            handoff_path=handoff_path,
            request_id=request_id,
        )
    )


def _build_windows_silent_bootstrap_command(
    path: Path,
    *,
    restart_path: Path | None = None,
    log_path: Path | None = None,
    handoff_path: Path | None = None,
    request_id: str = "",
    script_dir: Path | None = None,
) -> list[str]:
    target_dir = script_dir or _install_script_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = _install_script_stem(path, request_id)
    worker_script = _build_windows_installer_worker_script(
        path,
        silent=True,
        restart_path=restart_path,
        log_path=log_path,
        handoff_path=handoff_path,
        request_id=request_id,
    )
    worker_path = target_dir / f"{stem}-worker.ps1"
    bootstrap_path = target_dir / f"{stem}-bootstrap.ps1"
    _write_powershell_script(worker_path, worker_script)
    script = windows_install_helper.build_windows_silent_bootstrap_script(
        path,
        log_path=log_path,
        handoff_path=handoff_path,
        request_id=request_id,
        powershell_executable=_resolve_powershell_executable(),
        worker_path=worker_path,
    )
    _write_powershell_script(bootstrap_path, script)
    return _build_windows_powershell_file_command(bootstrap_path)


def _startfile_windows_installer(path: Path) -> bool:
    launcher = getattr(os, "startfile", None)
    if launcher is None:
        return False
    launcher(str(path))
    return True


def _wait_for_port(port: int, timeout: float = 15.0) -> bool:
    """等待端口变为可用，返回是否成功。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _is_port_active(port):
            return True
        time.sleep(0.3)
    return False


def _truthy_env(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if 0 < value < 65536 else default


def _kill_process_tree(pid: int) -> None:
    """终止进程及其所有子进程（Windows 使用 taskkill /T，其他平台使用 SIGTERM）。"""
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
            )
        else:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        pass


def _use_standby(dev_mode: bool) -> bool:
    return (sys.platform == "win32" and not dev_mode
            and os.getenv("LARKSYNC_RUNTIME_PROFILE", "") in {"", "production", "synthetic_test"}
            and not _truthy_env(os.getenv("LARKSYNC_KEEP_BACKEND_RUNNING"))
            and (getattr(sys, "frozen", False) or _truthy_env(os.getenv("LARKSYNC_TEST_STANDBY"))))


class _PackagedIcon:
    """pystray 在 Windows 上通过 save(file, format="ICO") 取得图标。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def save(self, file: Any, format: str) -> None:
        if format != "ICO":
            raise ValueError(format)
        file.write(self.path.read_bytes())


class LarkSyncTray:
    """LarkSync 系统托盘应用。"""

    _window_lock = threading.Lock()
    _activation_server: DesktopWindowControlServer | None = None

    def __init__(self, dev_mode: bool = False, *, standby_smoke: bool = False) -> None:
        self._standby_smoke = standby_smoke
        self._dev_mode = dev_mode
        if _use_standby(dev_mode):
            from apps.tray.standby import StandbyBackend
            self._backend = StandbyBackend(self._window_open)
        else:
            from apps.tray.backend_manager import BackendManager
            self._backend = BackendManager(dev_mode=dev_mode)
        self._vite_process: subprocess.Popen | None = None
        self._desktop_window_process: subprocess.Popen | None = None
        self._desktop_window_control_file: Path | None = None
        self._icon: pystray.Icon | None = None
        self._current_state = "idle"
        self._poller_thread: threading.Thread | None = None
        self._running = False
        self._last_conflict_count: int = 0

        # 确保图标已生成
        if not getattr(sys, "frozen", False):
            generate_icons()

    # ---- 公共方法 ----

    def run(self) -> None:
        """启动托盘应用（阻塞式）。"""
        if not HAS_TRAY:
            print("错误：未检测到托盘依赖（pystray / Pillow），无法显示系统托盘图标。")
            if _TRAY_IMPORT_ERROR:
                print(f"导入详情：{_TRAY_IMPORT_ERROR}")
            print("请先安装依赖：")
            print("  python -m pip install -r apps/backend/requirements.txt")
            if self._dev_mode and _truthy_env(os.getenv("LARKSYNC_ALLOW_HEADLESS_DEV")):
                print("检测到 LARKSYNC_ALLOW_HEADLESS_DEV=1，进入无托盘开发模式。")
                self._run_headless_dev_mode()
                return
            sys.exit(1)

        self._running = True

        try:
            if not self._standby_smoke:
                repair_autostart_if_needed()
        except Exception:
            pass

        # 注册 atexit 确保无论如何退出都清理子进程
        atexit.register(self._cleanup_all)

        # dev 模式：先启动 Vite 前端开发服务器
        if self._dev_mode:
            self._start_vite()

        # 启动后端
        mode_label = "开发" if self._dev_mode else "生产"
        print(f"正在启动 LarkSync 后端（{mode_label}模式）...")
        success = self._backend.start(wait=True)

        if (not success and not self._standby_smoke
                and getattr(self._backend, "listener_unavailable", False)
                and os.getenv("LARKSYNC_RUNTIME_PROFILE", "production") == "production"):
            # 保留从相同数据目录复用外部后端的旧入口，复用前由原管理器核验。
            from apps.tray.backend_manager import BackendManager
            self._backend = BackendManager(dev_mode=False)
            success = self._backend.start(wait=True)
        if self._standby_smoke and not success:
            raise RuntimeError("隔离后台未启动")
        if success and not self._standby_smoke:
            # dev 模式：等待 Vite 端口就绪后再打开浏览器
            if self._dev_mode:
                print("等待 Vite 前端就绪...")
                if _wait_for_port(VITE_DEV_PORT, timeout=15):
                    dashboard = f"{VITE_DEV_URL}/"
                    print(f"Vite 就绪，打开桌面窗口: {dashboard}")
                else:
                    print("警告：Vite 启动超时，尝试打开 3666...")
                    dashboard = f"{VITE_DEV_URL}/"
            else:
                dashboard = get_dashboard_url()
                print(f"后端已就绪，打开桌面窗口: {dashboard}")
            launch_result = self._open_desktop_window(dashboard)
            launch_message = getattr(launch_result, "message", "") or "桌面窗口已启动。"
            if getattr(launch_result, "mode", None) == "browser":
                print(f"桌面窗口不可用，已回退浏览器: {dashboard}；原因：{launch_message}")
            self._notify(
                "LarkSync 已启动",
                launch_message if getattr(launch_result, "mode", None) == "browser"
                else "桌面窗口已启动；关闭窗口后同步服务仍会在托盘中运行。",
                category="startup",
            )
        elif not success:
            print("警告：后端启动失败，请检查日志。")

        if sys.platform == "win32":
            self._activation_server = self._start_activation_server()

        # 启动状态轮询线程
        self._poller_thread = threading.Thread(
            target=self._poll_status_loop,
            daemon=True,
            name="status-poller",
        )
        self._poller_thread.start()

        # 创建托盘图标（此调用会阻塞）
        # 使用 try/finally 确保退出时清理
        self._icon = pystray.Icon(
            name="LarkSync",
            icon=self._load_icon("idle"),
            title="LarkSync — 同步服务",
            menu=self._build_menu(),
        )
        try:
            self._icon.run(setup=self._on_tray_ready)
        finally:
            # pystray.run() 退出后（无论是正常退出还是异常），清理所有子进程
            self._cleanup_all()

    def _run_headless_dev_mode(self) -> None:
        """缺少托盘依赖时的开发模式降级入口。"""
        self._running = True
        atexit.register(self._cleanup_all)
        self._start_vite()
        print("正在启动后端服务（无托盘模式）...")
        success = self._backend.start(wait=True)
        if success:
            print(f"后端就绪，打开桌面窗口: {VITE_DEV_URL}/")
            self._open_desktop_window(f"{VITE_DEV_URL}/")
        else:
            print("警告：后端启动失败，请检查日志。")
        try:
            while self._running:
                if self._handle_pending_install_request():
                    break
                self._backend.maybe_auto_restart()
                time.sleep(STATUS_POLL_INTERVAL)
        finally:
            self._cleanup_all()

    def stop(self) -> None:
        """退出托盘应用，关闭所有子进程。"""
        self._running = False
        self._cleanup_all()
        if getattr(self, "_icon", None):
            try:
                self._icon.stop()
            except Exception:
                pass

    def _cleanup_all(self) -> None:
        """清理所有子进程（Vite + 后端）。确保在任何退出场景下都被调用。"""
        self._running = False
        self._stop_activation_server()
        self._stop_desktop_window()
        self._stop_vite()
        self._backend.stop()

    def _stop_desktop_window(self) -> None:
        """停止托盘拉起的桌面窗口子进程。"""
        process = getattr(self, "_desktop_window_process", None)
        control_file = getattr(self, "_desktop_window_control_file", None)
        self._desktop_window_control_file = None
        if control_file is not None:
            control_file.unlink(missing_ok=True)
        if not process:
            return
        self._desktop_window_process = None
        try:
            if process.poll() is not None:
                return
        except Exception:
            return
        pid = getattr(process, "pid", None)
        if pid:
            _kill_process_tree(pid)
        try:
            process.wait(timeout=5)
        except Exception:
            pass

    def _monitor_desktop_window_exit(self, process: subprocess.Popen) -> None:
        """把 macOS 桌面窗口的正常退出视为用户明确退出整个应用。"""
        try:
            return_code = process.wait()
        except Exception:
            return
        if process is not getattr(self, "_desktop_window_process", None):
            return
        self._desktop_window_process = None
        control_file = getattr(self, "_desktop_window_control_file", None)
        self._desktop_window_control_file = None
        if control_file is not None:
            control_file.unlink(missing_ok=True)
        if return_code == 0 and getattr(self, "_running", False):
            self.stop()

    # ---- Vite 前端开发服务器管理 ----

    def _start_vite(self) -> None:
        """启动 Vite 前端开发服务器（仅 dev 模式）。"""
        npm_cmd = "npm.cmd" if sys.platform == "win32" else "npm"
        frontend_dir = str(FRONTEND_DIR)

        print(f"正在启动 Vite 前端开发服务器（端口 {VITE_DEV_PORT}）...")

        # 日志文件
        log_dir = _data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        vite_log_path = log_dir / "vite-dev.log"
        vite_log = open(vite_log_path, "a", encoding="utf-8")

        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

        try:
            self._vite_process = subprocess.Popen(
                [npm_cmd, "run", "dev"],
                cwd=frontend_dir,
                creationflags=creationflags,
                stdout=vite_log,
                stderr=vite_log,
            )
            print(f"Vite 已启动 (PID {self._vite_process.pid})，日志: {vite_log_path}")
        except Exception as exc:
            print(f"警告：Vite 启动失败: {exc}")
            self._vite_process = None

    def _stop_vite(self) -> None:
        """停止 Vite 前端开发服务器。"""
        if not self._vite_process:
            return
        pid = self._vite_process.pid
        _kill_process_tree(pid)
        try:
            self._vite_process.wait(timeout=5)
        except Exception:
            pass
        self._vite_process = None
        print("Vite 前端开发服务器已停止")

    # ---- 菜单构建 ----

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem(
                self._status_text,
                None,
                enabled=False,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "打开 LarkSync",
                self._on_open_desktop_window,
                default=True,  # 双击图标的默认动作
            ),
            pystray.MenuItem(
                "立即同步",
                self._on_sync_now,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("活动与问题", self._on_open_logs),
            pystray.MenuItem("设置", self._on_open_settings),
            pystray.MenuItem(
                "更多",
                pystray.Menu(
                    pystray.MenuItem(
                        "在浏览器中打开",
                        self._on_open_browser_dashboard,
                    ),
                    pystray.MenuItem(
                        "开机自启动",
                        self._on_toggle_autostart,
                        checked=lambda _: is_autostart_enabled(),
                    ),
                ),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出 LarkSync", self._on_quit),
        )

    def _status_text(self, _item=None) -> str:
        """动态生成状态文字。"""
        state_labels = {
            "idle": "空闲",
            "syncing": "同步中",
            "error": "需要处理",
            "paused": "已暂停",
        }
        return f"LarkSync · {state_labels.get(self._current_state, '未知')}"

    # ---- 菜单回调 ----

    def _get_frontend_url(self) -> str:
        """获取当前前端 URL。dev 模式固定返回 3666。"""
        if self._dev_mode:
            return VITE_DEV_URL
        return get_dashboard_url().rstrip("/")

    def _start_activation_server(self) -> DesktopWindowControlServer:
        # A second Windows shortcut launch must work even with no WebView.
        server = DesktopWindowControlServer(
            _activation_control_file(), lambda _url: self._on_open_desktop_window()
        )
        server.start()
        return server

    def _stop_activation_server(self) -> None:
        if self._activation_server is not None:
            self._activation_server.stop()
            self._activation_server = None

    def _window_open(self) -> bool:
        process = self._desktop_window_process
        return process is not None and process.poll() is None

    def _open_desktop_window(self, url: str):
        with self._window_lock:
            return self._open_or_restore_window(url)

    def _open_or_restore_window(self, url: str):
        existing = getattr(self, "_desktop_window_process", None)
        if existing is not None:
            try:
                if existing.poll() is None:
                    control_file = getattr(self, "_desktop_window_control_file", None)
                    process_id = int(getattr(existing, "pid", 0) or 0)
                    grant_desktop_window_foreground_permission(process_id)
                    restored = bool(
                        control_file is not None
                        and send_desktop_window_command(control_file, url=url)
                    )
                    return DesktopWindowLaunchResult(
                        opened=True,
                        mode="webview",
                        url=url,
                        message=(
                            "已恢复并置前桌面窗口。"
                            if restored
                            else "桌面窗口正在启动。"
                        ),
                        pid=getattr(existing, "pid", None),
                        process=existing,
                    )
            except Exception:
                pass
            self._desktop_window_process = None
            self._desktop_window_control_file = None

        result = open_desktop_window(url)
        if getattr(result, "mode", None) == "webview":
            process = getattr(result, "process", None)
            if process is not None:
                self._desktop_window_process = process
                self._desktop_window_control_file = getattr(result, "control_file", None)
                if sys.platform == "darwin":
                    threading.Thread(
                        target=self._monitor_desktop_window_exit,
                        args=(process,),
                        daemon=True,
                        name="larksync-macos-window-exit",
                    ).start()
        return result

    def _on_open_desktop_window(self, icon=None, item=None) -> None:
        self._open_desktop_window(f"{self._get_frontend_url()}/")

    def _on_open_browser_dashboard(self, icon=None, item=None) -> None:
        open_browser_dashboard(f"{self._get_frontend_url()}/")

    def _on_open_settings(self, icon=None, item=None) -> None:
        self._open_desktop_window(f"{self._get_frontend_url()}/#settings")

    def _on_open_logs(self, icon=None, item=None) -> None:
        self._open_desktop_window(f"{self._get_frontend_url()}/#activity")

    def _on_sync_now(self, icon=None, item=None) -> None:
        """触发所有启用任务立即运行。"""
        try:
            import urllib.request
            # 获取任务列表
            req = urllib.request.Request(f"{BACKEND_URL}/sync/tasks")
            with urllib.request.urlopen(req, timeout=5) as resp:
                tasks = json.loads(resp.read())
            # 逐个触发
            for task in tasks:
                if task.get("enabled"):
                    run_req = urllib.request.Request(
                        f"{BACKEND_URL}/sync/tasks/{task['id']}/run",
                        method="POST",
                        data=b"",
                    )
                    urllib.request.urlopen(run_req, timeout=10)
        except Exception:
            pass  # 静默失败，状态轮询会反映实际情况

    def _on_toggle_autostart(self, icon=None, item=None) -> None:
        """切换开机自启动。"""
        target_state = not is_autostart_enabled()
        changed = enable_autostart() if target_state else disable_autostart()
        actual_state = is_autostart_enabled()
        if changed and actual_state == target_state:
            state_text = "已启用" if actual_state else "已禁用"
            self._notify(f"开机自启动{state_text}", f"LarkSync 开机自启动已{state_text}。")
        else:
            self._notify("开机自启动设置失败", "请检查当前账号的系统权限后重试。")
        if self._icon:
            self._icon.update_menu()

    def _on_quit(self, icon=None, item=None) -> None:
        """退出应用。"""
        self.stop()

    def _handle_pending_install_request(self) -> bool:
        request = _load_install_request()
        if not request:
            return False
        request_id = str(request.get("request_id") or "").strip()
        installer_path = request["installer_path"]
        if _install_request_is_stale(installer_path):
            _append_install_launch_log(
                f"忽略过期安装请求: {installer_path} (current={_read_current_app_version() or '-'} request={_extract_installer_version(installer_path) or '-'})"
            )
            _clear_install_request()
            _clear_install_handoff()
            return False
        silent = bool(request.get("silent", False))
        restart_path = str(request.get("restart_path") or "").strip() or None
        created_at = float(request.get("created_at") or 0.0)
        if created_at > 0 and (time.time() - created_at) < _INSTALL_REQUEST_MIN_AGE_SECONDS:
            return False
        quiesced = False
        try:
            _clear_install_handoff()
            _append_install_launch_log(
                f"准备启动安装包: {installer_path} (silent={silent} restart={restart_path or '-'})"
            )
            self._validate_install_targets(installer_path, restart_path=restart_path)
            self._quiesce_for_install()
            quiesced = True
            self._schedule_installer_launch(
                installer_path,
                silent=silent,
                restart_path=restart_path,
                request_id=request_id,
            )
        except Exception as exc:
            _append_install_launch_log(f"启动安装包失败: {installer_path} ({type(exc).__name__}: {exc})")
            print(f"警告：启动安装程序失败: {exc}")
            if quiesced:
                self._resume_after_failed_install_launch()
            _clear_install_request()
            self._notify(
                "更新安装启动失败",
                "安装程序未能成功接管，本次更新已取消，请重新下载后再试。",
                category="update",
            )
            return False
        _clear_install_request()
        _append_install_launch_log(f"已调度安装包启动: {installer_path}")
        self._notify(
            "正在启动更新安装",
            _install_launch_notice(),
            category="update",
        )
        self.stop()
        return True

    @staticmethod
    def _validate_install_targets(
        installer_path: str,
        *,
        restart_path: str | None,
    ) -> None:
        path = Path(installer_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"安装包不存在: {path}")
        if restart_path:
            restart_target = Path(restart_path).expanduser().resolve()
            if not restart_target.is_file():
                raise FileNotFoundError(f"重启程序不存在: {restart_target}")

    def _quiesce_for_install(self) -> None:
        _append_install_launch_log("更新安装前停止桌面窗口、开发服务与后端")
        self._stop_activation_server()
        self._stop_desktop_window()
        self._stop_vite()
        if not self._backend.stop_for_update():
            raise RuntimeError("后端未完全退出，已中止更新安装")
        _append_install_launch_log("更新安装前后端已完全退出")

    def _resume_after_failed_install_launch(self) -> None:
        _append_install_launch_log("安装器接管失败，尝试恢复后端服务")
        try:
            if self._dev_mode:
                self._start_vite()
            if not self._backend.start(wait=True):
                _append_install_launch_log("安装器接管失败后，后端恢复启动未成功")
            if sys.platform == "win32" and self._running and self._activation_server is None:
                self._activation_server = self._start_activation_server()
        except Exception as exc:
            _append_install_launch_log(
                f"安装器接管失败后恢复异常: {type(exc).__name__}: {exc}"
            )

    def _schedule_installer_launch(
        self,
        installer_path: str,
        *,
        silent: bool = False,
        restart_path: str | None = None,
        request_id: str = "",
    ) -> None:
        path = Path(installer_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"安装包不存在: {path}")
        restart_target: Path | None = None
        if restart_path:
            restart_target = Path(restart_path).expanduser().resolve()
            if not restart_target.is_file():
                raise FileNotFoundError(f"重启程序不存在: {restart_target}")

        if sys.platform == "win32":
            if silent:
                _launch_hidden_helper_process(
                    _build_windows_silent_bootstrap_command(
                        path,
                        restart_path=restart_target,
                        log_path=update_logs_dir() / "update-install.log",
                        handoff_path=_install_handoff_path(),
                        request_id=request_id,
                    ),
                    close_fds=True,
                    on_fallback=_append_install_launch_log,
                )
                handoff = _wait_for_ready_install_handoff(request_id)
                if not handoff:
                    raise RuntimeError("静默安装接管超时，安装程序未返回接管确认")
                stage = str(handoff.get("stage") or "").strip()
                if stage == "helper_started" or stage == "installer_started":
                    return
                if stage == "bootstrap_started":
                    message = str(handoff.get("message") or "").strip()
                    detail = f" ({message})" if message else ""
                    raise RuntimeError(f"静默安装 worker 未确认接管{detail}")
                message = str(handoff.get("message") or "").strip() or "静默安装接管失败"
                raise RuntimeError(message)
                return
            try:
                if _startfile_windows_installer(path):
                    _append_install_launch_log(f"已请求 ShellExecute 启动安装包: {path}")
                    return
            except OSError as exc:
                _append_install_launch_log(
                    f"ShellExecute 启动失败，回退 PowerShell: {path} ({type(exc).__name__}: {exc})"
                )
            creationflags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            subprocess.Popen(
                _build_windows_installer_launch_command(
                    path,
                    restart_path=restart_target,
                    log_path=update_logs_dir() / "update-install.log",
                ),
                creationflags=creationflags,
                close_fds=True,
            )
            return

        if sys.platform == "darwin":
            subprocess.Popen(["/usr/bin/open", str(path)], close_fds=True)
            return

        opener = "xdg-open"
        subprocess.Popen([opener, str(path)], close_fds=True)

    # ---- 状态轮询 ----

    def _poll_status_loop(self) -> None:
        """后台线程：定期查询后端状态并更新图标。"""
        while self._running:
            try:
                if self._handle_pending_install_request():
                    return
                # 检查后端是否需要重启
                needs_notify = self._backend.maybe_auto_restart()
                if needs_notify:
                    self._set_state("error")
                    notifier.notify_backend_crash()
                    time.sleep(STATUS_POLL_INTERVAL)
                    continue

                # 查询聚合状态
                status = self._fetch_tray_status()
                unresolved = status.get("unresolved_problems") if status else None
                if (
                    status is None
                    or not status.get("backend_running")
                    or type(unresolved) is not int
                    or unresolved < 0
                ):
                    self._set_state("error")
                else:
                    conflicts = int(status.get("unresolved_conflicts", 0) or 0)
                    if conflicts > 0:
                        if conflicts > self._last_conflict_count:
                            self._notify(
                                "检测到未解决的同步冲突",
                                f"当前有 {conflicts} 个冲突，请在管理面板处理。",
                                category="conflict",
                            )
                        self._last_conflict_count = conflicts
                        self._set_state("error")
                        time.sleep(STATUS_POLL_INTERVAL)
                        continue
                    self._last_conflict_count = 0

                    if unresolved > 0:
                        self._set_state("error")
                    elif status.get("tasks_running", 0) > 0:
                        self._set_state("syncing")
                    else:
                        self._set_state("idle")

            except Exception:
                self._set_state("error")  # 轮询异常不应中断，也不能保留正常状态。

            time.sleep(STATUS_POLL_INTERVAL)

    def _fetch_tray_status(self) -> dict | None:
        """获取本轮或休眠前最后一次托盘状态。"""
        if hasattr(self._backend, "tray_status"):
            return self._backend.tray_status()
        try:
            import urllib.request
            req = urllib.request.Request(TRAY_STATUS_URL)
            with urllib.request.urlopen(req, timeout=3) as resp:
                return json.loads(resp.read())
        except Exception:
            return None

    # ---- 图标与通知 ----

    def _set_state(self, state: str) -> None:
        """更新托盘图标状态。"""
        if state == self._current_state:
            return
        self._current_state = state
        if self._icon:
            self._icon.icon = self._load_icon(state)
            self._icon.title = self._status_text()
            self._mark_macos_template_icon()

    def _on_tray_ready(self, icon: Any) -> None:
        """让托盘后端显示图标，并在 macOS 上启用系统 Template 渲染。"""
        icon.visible = True
        if getattr(self, "_standby_smoke", False):
            # 测试实例只运行托盘消息循环，不打开窗口。自测超时自动退出。
            deadline = time.monotonic() + 300
            while self._running and time.monotonic() < deadline:
                if (_data_dir() / "smoke-finished").exists():
                    break
                time.sleep(0.25)
            icon.stop()
            return
        self._mark_macos_template_icon()

    def _mark_macos_template_icon(self) -> bool:
        if sys.platform != "darwin" or self._icon is None:
            return False
        native_image = getattr(self._icon, "_icon_image", None)
        setter = getattr(native_image, "setTemplate_", None)
        if not callable(setter):
            return False
        setter(True)
        return True

    def _load_icon(self, state: str) -> Any:
        """加载指定状态的图标。"""
        icon_path = (
            get_macos_icon_path(state)
            if sys.platform == "darwin"
            else get_icon_path(state)
        )
        if sys.platform == "win32" and icon_path and getattr(sys, "frozen", False):
            ico = icon_path.with_suffix(".ico")
            if ico.is_file():
                return _PackagedIcon(ico)
        from PIL import Image
        if icon_path and icon_path.is_file():
            return Image.open(str(icon_path))
        # fallback: 生成一个简单的彩色方块
        colors = {
            "idle": (16, 185, 129),
            "syncing": (51, 112, 255),
            "error": (244, 63, 94),
            "paused": (113, 113, 122),
        }
        color = colors.get(state, (113, 113, 122))
        img = Image.new("RGB", (64, 64), color)
        return img

    def _notify(self, title: str, message: str, category: str = "") -> None:
        """发送系统通知（通过 notifier 模块，支持去重）。"""
        notifier.notify(title, message, category=category)


def _acquire_lock() -> bool:
    """
    单实例锁：防止多个托盘同时运行。
    使用端口绑定方式实现跨平台锁。
    """
    global _LOCK_SOCKET
    if _LOCK_SOCKET is not None:
        return True

    lock_port = _int_env("LARKSYNC_LOCK_PORT", 48901)  # 用一个不常见端口作为锁
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", lock_port))
        sock.listen(1)
        # 保持全局引用，防止局部变量释放后锁失效。
        _LOCK_SOCKET = sock
        return True
    except OSError:
        return False


def _release_lock() -> None:
    global _LOCK_SOCKET
    if _LOCK_SOCKET is None:
        return
    try:
        _LOCK_SOCKET.close()
    except Exception:
        pass
    _LOCK_SOCKET = None


def _configure_macos_tray_activation_policy(*, appkit: Any | None = None) -> bool:
    """Keep the tray owner out of Dock/App Switcher; the WebView child stays regular."""
    if sys.platform != "darwin":
        return True
    try:
        cocoa = appkit or importlib.import_module("AppKit")
        policy = getattr(cocoa, "NSApplicationActivationPolicyAccessory", 1)
        result = cocoa.NSApplication.sharedApplication().setActivationPolicy_(policy)
        return result is not False
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return False


def _activation_control_file() -> Path:
    path = desktop_window_control_file()
    return path.with_name("tray-activation.json") if sys.platform == "win32" else path


def _activate_running_desktop_window(
    url: str,
    *,
    timeout: float = 5.0,
    interval: float = 0.1,
) -> bool:
    """Ask the primary instance to reveal its window without spawning another App."""
    deadline = time.monotonic() + max(timeout, 0.0)
    control_file = _activation_control_file()
    while True:
        if send_desktop_window_command(control_file, url=url):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(interval, 0.01))


def _parse_args() -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(
        description="LarkSync 系统托盘应用",
    )
    parser.add_argument(
        "--desktop-window",
        action="store_true",
        help="内部参数：启动桌面窗口宿主进程",
    )
    parser.add_argument("--standby-smoke", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--url", help=argparse.SUPPRESS)
    parser.add_argument("--title", default="LarkSync", help=argparse.SUPPRESS)
    parser.add_argument("--width", type=int, default=DEFAULT_WINDOW_WIDTH, help=argparse.SUPPRESS)
    parser.add_argument("--height", type=int, default=DEFAULT_WINDOW_HEIGHT, help=argparse.SUPPRESS)
    parser.add_argument("--min-width", type=int, default=DEFAULT_MIN_WIDTH, help=argparse.SUPPRESS)
    parser.add_argument("--min-height", type=int, default=DEFAULT_MIN_HEIGHT, help=argparse.SUPPRESS)
    parser.add_argument("--debug-window", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--control-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--dev",
        action="store_true",
        help="开发模式：启动 Vite 热重载 + uvicorn --reload",
    )
    return parser.parse_args()


def main() -> None:
    """入口函数。"""
    args = _parse_args()
    if args.desktop_window:
        from apps.tray.desktop_window import run_desktop_window

        if not args.url:
            raise SystemExit("--desktop-window requires --url")
        raise SystemExit(
            run_desktop_window(
                args.url,
                title=args.title,
                width=args.width,
                height=args.height,
                min_width=args.min_width,
                min_height=args.min_height,
                debug=args.debug_window,
                control_file=args.control_file,
            )
        )

    if args.standby_smoke and not (
        _use_standby(args.dev)
        and os.getenv("LARKSYNC_RUNTIME_PROFILE") == "synthetic_test"
        and os.getenv("LARKSYNC_TOKEN_STORE") == "file"
        and os.getenv("LARKSYNC_DATA_DIR")
        and _int_env("LARKSYNC_BACKEND_PORT", DEFAULT_BACKEND_PORT) not in RESERVED_PRODUCTION_BACKEND_PORTS
        and _int_env("LARKSYNC_LOCK_PORT", 48901) != 48901
    ):
        raise SystemExit("待机自测仅允许独立合成环境")

    _configure_macos_tray_activation_policy()

    # 托管工作进程在 launcher._validate_backend_runtime 中使用完整配置做同一检查。
    if not _use_standby(args.dev):
        from src.core.config import ConfigManager, RuntimeProfile
        from src.core.runtime_safety import validate_runtime_environment

        runtime_config = ConfigManager.get().config
        lock_port = _int_env("LARKSYNC_LOCK_PORT", 48901)
        production_backend_running = (
            runtime_config.runtime_profile is not RuntimeProfile.production
            and any(
                _is_port_active(port, host="127.0.0.1")
                for port in RESERVED_PRODUCTION_BACKEND_PORTS
            )
        )
        startup_issues = validate_runtime_environment(
            runtime_config,
            backend_port=_int_env("LARKSYNC_BACKEND_PORT", DEFAULT_BACKEND_PORT),
            lock_port=lock_port,
            runtime_data_dir=_data_dir(),
            explicit_data_dir=bool((os.getenv("LARKSYNC_DATA_DIR") or "").strip()),
            production_backend_running=production_backend_running,
        )
        if startup_issues:
            print("LarkSync 运行配置安全检查失败：")
            for issue in startup_issues:
                print(f"- {issue}")
            return

    if not _acquire_lock():
        print("LarkSync 已在运行中，请勿重复启动。")
        if not _activate_running_desktop_window(get_dashboard_url()):
            print("现有窗口仍在启动，请稍后从 Dock 或菜单栏打开。")
        return

    if args.dev:
        print("=" * 50)
        print("  LarkSync 开发模式")
        print(f"  前端: {VITE_DEV_URL} (Vite HMR)")
        print(f"  后端: {BACKEND_URL} (uvicorn --reload)")
        print("  退出: 托盘右键「退出」或 Ctrl+C")
        print("=" * 50)

    app = LarkSyncTray(dev_mode=args.dev, standby_smoke=args.standby_smoke)
    try:
        app.run()
    except KeyboardInterrupt:
        pass  # run() 的 finally 会处理清理
    finally:
        _release_lock()
        print("\n正在关闭 LarkSync...")
        app._cleanup_all()


if __name__ == "__main__":
    main()
