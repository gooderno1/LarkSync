"""Desktop window host for the tray application.

The tray process owns backend lifecycle and status polling. The desktop
window runs in a separate child process so pywebview's GUI event loop does
not compete with pystray's event loop.
"""

from __future__ import annotations

import argparse
import ctypes
import importlib
import importlib.util
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from src.core.paths import data_dir


DEFAULT_WINDOW_TITLE = "LarkSync"
DEFAULT_WINDOW_WIDTH = 1360
DEFAULT_WINDOW_HEIGHT = 900
DEFAULT_MIN_WIDTH = 1080
DEFAULT_MIN_HEIGHT = 720
WINDOWS_TITLEBAR_CAPTION_COLOR = "#EAF2F8"
WINDOWS_TITLEBAR_TEXT_COLOR = "#24364F"
WINDOWS_TITLEBAR_BORDER_COLOR = "#B9CBE0"

_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36

_SW_RESTORE = 9
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2

LaunchMode = Literal["webview", "browser"]

_MACOS_QUIT_DELEGATE: Any | None = None
_MACOS_QUIT_DELEGATE_CLASS: Any | None = None
_MACOS_QUIT_CALLBACK: Callable[[], Any] | None = None
_MACOS_REOPEN_CALLBACK: Callable[[], Any] | None = None


def _colorref_from_hex(value: str) -> int:
    """Convert an RGB hex color to the BGR COLORREF expected by DWM."""
    normalized = value.strip().lstrip("#")
    if len(normalized) != 6:
        raise ValueError(f"Expected a six-digit RGB color, got {value!r}")
    red = int(normalized[0:2], 16)
    green = int(normalized[2:4], 16)
    blue = int(normalized[4:6], 16)
    return red | (green << 8) | (blue << 16)


def _apply_windows_titlebar_palette(window: Any) -> None:
    """Apply a subtle native caption palette while preserving system chrome."""
    if sys.platform != "win32":
        return
    try:
        native = window.native
        hwnd = int(native.Handle.ToInt64())
        setter = ctypes.windll.dwmapi.DwmSetWindowAttribute
        for attribute, color in (
            (_DWMWA_BORDER_COLOR, WINDOWS_TITLEBAR_BORDER_COLOR),
            (_DWMWA_CAPTION_COLOR, WINDOWS_TITLEBAR_CAPTION_COLOR),
            (_DWMWA_TEXT_COLOR, WINDOWS_TITLEBAR_TEXT_COLOR),
        ):
            colorref = ctypes.c_int(_colorref_from_hex(color))
            setter(hwnd, attribute, ctypes.byref(colorref), ctypes.sizeof(colorref))
    except (AttributeError, OSError, TypeError, ValueError):
        # Older Windows builds may not support caption color attributes.
        return


def grant_desktop_window_foreground_permission(
    process_id: int,
    *,
    user32: Any | None = None,
) -> bool:
    """Let the WebView child process activate after a user tray action."""
    if sys.platform != "win32":
        return True
    if process_id <= 0:
        return False
    try:
        windows_api = user32 or ctypes.windll.user32
        return bool(windows_api.AllowSetForegroundWindow(int(process_id)))
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def bring_desktop_window_to_front(
    window: Any,
    *,
    user32: Any | None = None,
    appkit: Any | None = None,
    app_helper: Any | None = None,
) -> bool:
    """Activate a restored desktop window using the native platform API."""
    if sys.platform == "darwin":
        try:
            cocoa = appkit or importlib.import_module("AppKit")
            main_thread = app_helper or importlib.import_module("PyObjCTools.AppHelper")

            def activate() -> None:
                application = cocoa.NSApplication.sharedApplication()
                unhide = getattr(application, "unhide_", None)
                if callable(unhide):
                    unhide(None)
                application.activateIgnoringOtherApps_(True)
                native = getattr(window, "native", None)
                make_key = getattr(native, "makeKeyAndOrderFront_", None)
                if callable(make_key):
                    make_key(None)

            main_thread.callAfter(activate)
            return True
        except (AttributeError, ImportError, OSError, TypeError, ValueError):
            return False
    if sys.platform != "win32":
        return True
    try:
        native = window.native
        handle = native.Handle
        hwnd = int(handle.ToInt64()) if hasattr(handle, "ToInt64") else int(handle)
        windows_api = user32 or ctypes.windll.user32

        windows_api.ShowWindowAsync(hwnd, _SW_RESTORE)
        windows_api.BringWindowToTop(hwnd)
        if bool(windows_api.SetForegroundWindow(hwnd)):
            return True

        flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW
        raised = bool(
            windows_api.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0, flags)
        )
        lowered = bool(
            windows_api.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        )
        windows_api.BringWindowToTop(hwnd)
        windows_api.SetForegroundWindow(hwnd)
        foreground = int(windows_api.GetForegroundWindow())
        return foreground == hwnd or (raised and lowered)
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _install_macos_quit_delegate(
    *,
    on_quit: Callable[[], Any] | None = None,
    on_reopen: Callable[[], Any] | None = None,
    appkit: Any | None = None,
    app_helper: Any | None = None,
    foundation: Any | None = None,
    delegate_factory: Callable[[], Any] | None = None,
) -> bool:
    """让 macOS 的退出命令结束进程，同时保留红色关闭按钮隐藏窗口。"""
    if sys.platform != "darwin":
        return True
    try:
        cocoa = appkit or importlib.import_module("AppKit")
        main_thread = app_helper or importlib.import_module("PyObjCTools.AppHelper")

        def install() -> None:
            global _MACOS_QUIT_CALLBACK, _MACOS_QUIT_DELEGATE
            global _MACOS_QUIT_DELEGATE_CLASS, _MACOS_REOPEN_CALLBACK
            _MACOS_QUIT_CALLBACK = on_quit
            _MACOS_REOPEN_CALLBACK = on_reopen
            if delegate_factory is not None:
                delegate = delegate_factory()
            else:
                base = foundation or importlib.import_module("Foundation")
                if _MACOS_QUIT_DELEGATE_CLASS is None:
                    class LarkSyncQuitDelegate(base.NSObject):
                        def applicationShouldTerminate_(self, _application):
                            callback = _MACOS_QUIT_CALLBACK
                            if callback is not None:
                                callback()
                            return base.YES

                        def applicationSupportsSecureRestorableState_(self, _application):
                            return base.YES

                        def applicationShouldHandleReopen_hasVisibleWindows_(
                            self,
                            _application,
                            has_visible_windows,
                        ):
                            if not has_visible_windows:
                                callback = _MACOS_REOPEN_CALLBACK
                                if callback is not None:
                                    callback()
                            return base.YES

                    _MACOS_QUIT_DELEGATE_CLASS = LarkSyncQuitDelegate
                delegate = _MACOS_QUIT_DELEGATE_CLASS.alloc().init()
            _MACOS_QUIT_DELEGATE = delegate
            cocoa.NSApplication.sharedApplication().setDelegate_(delegate)

        main_thread.callAfter(install)
        return True
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return False


@dataclass(frozen=True)
class DesktopWindowLaunchResult:
    opened: bool
    mode: LaunchMode
    url: str
    message: str = ""
    pid: int | None = None
    process: Any | None = None
    control_file: Path | None = None


def _schedule_daemon(action: Callable[[], Any]) -> None:
    threading.Thread(target=action, name="larksync-window-action", daemon=True).start()


def _make_hide_on_close_handler(
    window: Any,
    *,
    scheduler: Callable[[Callable[[], Any]], None] = _schedule_daemon,
    appkit: Any | None = None,
    app_helper: Any | None = None,
) -> Callable[[], bool]:
    """Convert the native close button into hide-to-tray.

    pywebview invokes the locked ``closing`` event on the GUI thread. Hiding
    from a daemon thread lets the handler return ``False`` first, which
    cancels destruction without deadlocking the WinForms dispatcher.
    """

    if sys.platform == "darwin":
        def _hide_macos_application() -> bool:
            try:
                cocoa = appkit or importlib.import_module("AppKit")
                main_thread = app_helper or importlib.import_module("PyObjCTools.AppHelper")

                def hide_application() -> None:
                    cocoa.NSApplication.sharedApplication().hide_(None)

                # Let windowShouldClose_ return first. Hiding the application,
                # rather than ordering a fullscreen NSWindow out, lets macOS
                # leave the fullscreen Space without showing a black frame.
                main_thread.callAfter(hide_application)
            except (AttributeError, ImportError, OSError, TypeError, ValueError):
                scheduler(window.hide)
            return False

        return _hide_macos_application

    def _hide_window() -> bool:
        scheduler(window.hide)
        return False

    return _hide_window


def _restore_window(window: Any, url: str) -> None:
    if url:
        window.load_url(url)
    window.restore()
    window.show()
    bring_desktop_window_to_front(window)


class DesktopWindowControlServer:
    """Small authenticated loopback channel used by the tray to reuse a window."""

    def __init__(
        self,
        control_file: Path,
        show: Callable[[str], None],
    ) -> None:
        self._control_file = Path(control_file)
        self._show = show
        self._token = secrets.token_urlsafe(32)
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()

    def start(self) -> None:
        if self._socket is not None:
            return
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(0.2)
        self._socket = listener
        port = int(listener.getsockname()[1])
        self._write_descriptor(port)
        self._thread = threading.Thread(
            target=self._serve,
            name="larksync-window-control",
            daemon=True,
        )
        self._thread.start()

    def _write_descriptor(self, port: int) -> None:
        self._control_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._control_file.with_suffix(f"{self._control_file.suffix}.tmp")
        temporary.write_text(
            json.dumps(
                {"pid": os.getpid(), "port": port, "token": self._token},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        temporary.replace(self._control_file)

    def _serve(self) -> None:
        listener = self._socket
        if listener is None:
            return
        while not self._stopping.is_set():
            try:
                connection, _address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with connection:
                connection.settimeout(0.5)
                try:
                    payload = json.loads(connection.recv(65536).decode("utf-8"))
                    if payload.get("token") != self._token:
                        raise PermissionError("invalid desktop control token")
                    if payload.get("action") != "show":
                        raise ValueError("unsupported desktop control action")
                    url = str(payload.get("url") or "").strip()
                    self._show(url)
                    response = {"ok": True}
                except Exception as exc:
                    response = {"ok": False, "error": type(exc).__name__}
                try:
                    connection.sendall(json.dumps(response).encode("utf-8"))
                except OSError:
                    pass

    def stop(self) -> None:
        self._stopping.set()
        listener = self._socket
        self._socket = None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)
        self._thread = None
        self._control_file.unlink(missing_ok=True)


def send_desktop_window_command(
    control_file: Path,
    *,
    url: str,
    timeout: float = 0.5,
) -> bool:
    """Restore, focus and optionally navigate the already-running window."""
    try:
        descriptor = json.loads(Path(control_file).read_text(encoding="utf-8"))
        port = int(descriptor["port"])
        token = str(descriptor["token"])
        request = json.dumps({"action": "show", "url": url, "token": token}).encode("utf-8")
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as connection:
            connection.settimeout(timeout)
            connection.sendall(request)
            response = json.loads(connection.recv(4096).decode("utf-8"))
        return response.get("ok") is True
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False


def _new_control_file() -> Path:
    return desktop_window_control_file()


def desktop_window_control_file() -> Path:
    """Return the per-runtime descriptor shared by primary and duplicate launches."""
    return data_dir() / "runtime" / "desktop-window-control.json"


def _truthy_env(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def webview_available() -> bool:
    """Return whether pywebview's import module is available."""
    return importlib.util.find_spec("webview") is not None


def open_browser_dashboard(
    url: str,
    *,
    browser_opener: Callable[[str], Any] = webbrowser.open,
) -> DesktopWindowLaunchResult:
    browser_opener(url)
    return DesktopWindowLaunchResult(
        opened=True,
        mode="browser",
        url=url,
        message="已使用浏览器 fallback 打开桌面工作台。",
    )


def _desktop_window_command(
    url: str,
    *,
    title: str,
    width: int,
    height: int,
    min_width: int,
    min_height: int,
    debug: bool = False,
    frozen: bool | None = None,
    executable: str | None = None,
    tray_app_path: Path | None = None,
    control_file: Path | None = None,
) -> list[str]:
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    python_executable = executable or sys.executable
    command = [python_executable]
    if not is_frozen:
        command.append(str(tray_app_path or (Path(__file__).resolve().parent / "launcher.py")))
    command.extend(
        [
            "--desktop-window",
            "--url",
            url,
            "--title",
            title,
            "--width",
            str(width),
            "--height",
            str(height),
            "--min-width",
            str(min_width),
            "--min-height",
            str(min_height),
        ]
    )
    if debug:
        command.append("--debug-window")
    if control_file is not None:
        command.extend(["--control-file", str(control_file)])
    return command


def _desktop_window_creationflags() -> int:
    if sys.platform != "win32":
        return 0
    return (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )


def open_desktop_window(
    url: str,
    *,
    title: str = DEFAULT_WINDOW_TITLE,
    width: int = DEFAULT_WINDOW_WIDTH,
    height: int = DEFAULT_WINDOW_HEIGHT,
    min_width: int = DEFAULT_MIN_WIDTH,
    min_height: int = DEFAULT_MIN_HEIGHT,
    debug: bool = False,
    browser_opener: Callable[[str], Any] = webbrowser.open,
    popen_factory: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
    webview_probe: Callable[[], bool] = webview_available,
    startup_grace_seconds: float = 0,
) -> DesktopWindowLaunchResult:
    """Launch the desktop window, falling back to the browser when needed."""
    if _truthy_env(os.getenv("LARKSYNC_FORCE_BROWSER")):
        result = open_browser_dashboard(url, browser_opener=browser_opener)
        return DesktopWindowLaunchResult(
            opened=result.opened,
            mode=result.mode,
            url=url,
            message="已按 LARKSYNC_FORCE_BROWSER 强制使用浏览器 fallback。",
        )

    if not webview_probe():
        result = open_browser_dashboard(url, browser_opener=browser_opener)
        return DesktopWindowLaunchResult(
            opened=result.opened,
            mode=result.mode,
            url=url,
            message="未检测到 pywebview/webview 模块，已回退浏览器。",
        )

    control_file = _new_control_file()
    command = _desktop_window_command(
        url,
        title=title,
        width=width,
        height=height,
        min_width=min_width,
        min_height=min_height,
        debug=debug,
        control_file=control_file,
    )
    try:
        process = popen_factory(
            command,
            close_fds=True,
            creationflags=_desktop_window_creationflags(),
        )
    except Exception as exc:
        result = open_browser_dashboard(url, browser_opener=browser_opener)
        return DesktopWindowLaunchResult(
            opened=result.opened,
            mode=result.mode,
            url=url,
            message=f"桌面窗口启动失败，已回退浏览器：{type(exc).__name__}: {exc}",
        )

    if hasattr(process, "poll") and startup_grace_seconds > 0:
        time.sleep(startup_grace_seconds)
        exit_code = process.poll()
        if exit_code is not None:
            result = open_browser_dashboard(url, browser_opener=browser_opener)
            return DesktopWindowLaunchResult(
                opened=result.opened,
                mode=result.mode,
                url=url,
                message=f"桌面窗口进程提前退出，已回退浏览器：exit={exit_code}",
            )

    return DesktopWindowLaunchResult(
        opened=True,
        mode="webview",
        url=url,
        pid=getattr(process, "pid", None),
        process=process,
        control_file=control_file,
        message="已打开桌面窗口。",
    )


def run_desktop_window(
    url: str,
    *,
    title: str = DEFAULT_WINDOW_TITLE,
    width: int = DEFAULT_WINDOW_WIDTH,
    height: int = DEFAULT_WINDOW_HEIGHT,
    min_width: int = DEFAULT_MIN_WIDTH,
    min_height: int = DEFAULT_MIN_HEIGHT,
    debug: bool = False,
    control_file: Path | None = None,
    smoke_result: Path | None = None,
    webview_module: Any | None = None,
) -> int:
    """Run a blocking pywebview window process."""
    smoke_path = Path(smoke_result) if smoke_result is not None else None
    webview = webview_module or importlib.import_module("webview")
    window_kwargs: dict[str, Any] = {
        "width": width,
        "height": height,
        "min_size": (min_width, min_height),
        "confirm_close": False,
        # Keep the Windows system frame until custom chrome also restores
        # edge resizing, snap layouts, the system menu, and accessibility.
        "frameless": False,
        "easy_drag": False,
        "background_color": "#F5FAFF",
    }
    try:
        window = webview.create_window(title, url, **window_kwargs)
    except TypeError:
        window_kwargs.pop("confirm_close", None)
        window = webview.create_window(title, url, **window_kwargs)
    if smoke_path is not None:
        _write_ui_smoke_state(
            smoke_path,
            {"completed": False, "ok": False, "stage": "window_created"},
        )
    if sys.platform == "win32" and getattr(getattr(window, "events", None), "shown", None) is not None:
        window.events.shown += _apply_windows_titlebar_palette
    if sys.platform == "darwin" and getattr(getattr(window, "events", None), "shown", None) is not None:
        window.events.shown += lambda: bring_desktop_window_to_front(window)
        window.events.shown += lambda: _install_macos_quit_delegate(
            on_reopen=lambda: bring_desktop_window_to_front(window),
        )
    closing_event = getattr(getattr(window, "events", None), "closing", None)
    # Windows releases the whole UI process on close. The tray owns sync
    # and remains available to create another window.
    if closing_event is not None and sys.platform != "win32":
        window.events.closing += _make_hide_on_close_handler(window)
    control_server = (
        DesktopWindowControlServer(control_file, lambda target: _restore_window(window, target))
        if control_file is not None
        else None
    )
    shown_event = getattr(getattr(window, "events", None), "shown", None)
    if control_server is not None and shown_event is not None:
        window.events.shown += control_server.start
    loaded_event = getattr(getattr(window, "events", None), "loaded", None)
    if smoke_path is not None and loaded_event is not None:
        def _on_smoke_page_loaded() -> None:
            _write_ui_smoke_state(
                smoke_path,
                {"completed": False, "ok": False, "stage": "page_loaded"},
            )
            _schedule_daemon(lambda: _run_ui_smoke_probe(window, smoke_path))

        window.events.loaded += _on_smoke_page_loaded
    start_kwargs: dict[str, Any] = {"debug": debug}
    if sys.platform == "win32":
        start_kwargs["gui"] = "edgechromium"
    if smoke_path is not None:
        _write_ui_smoke_state(
            smoke_path,
            {"completed": False, "ok": False, "stage": "webview_starting"},
        )
    try:
        try:
            webview.start(**start_kwargs)
        except TypeError:
            start_kwargs.pop("gui", None)
            webview.start(**start_kwargs)
    finally:
        if control_server is not None:
            control_server.stop()
    if smoke_path is not None:
        try:
            existing = json.loads(smoke_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}
        if isinstance(existing, dict) and existing.get("completed") and existing.get("ok"):
            return 0
        _write_ui_smoke_state(
            smoke_path,
            {
                "completed": True,
                "ok": False,
                "stage": "webview_exited",
                "error": "native WebView event loop exited before UI verification completed",
            },
        )
        return 1
    return 0


def _write_ui_smoke_state(result_path: Path, payload: dict[str, Any]) -> None:
    """Atomically publish native UI progress for the external DMG smoke."""
    payload = {**payload, "pid": int(payload.get("pid") or os.getpid())}
    result_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = result_path.with_suffix(f"{result_path.suffix}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(result_path)


def _run_ui_smoke_probe(window: Any, result_path: Path, timeout: float = 30.0) -> None:
    """在真实 WebView 中验证当前账号连接首屏，并输出机器可读结果。"""
    deadline = time.time() + max(timeout, 0.1)
    last_result: dict[str, Any] = {}
    last_error = ""
    script = """
        (() => {
          const root = document.querySelector('[data-account-connect-root="true"]');
          const action = document.querySelector('[data-testid="start-two-step-connect"]');
          const logo = document.querySelector('img[alt="LarkSync"]');
          const rect = action ? action.getBoundingClientRect() : null;
          const logoRect = logo ? logo.getBoundingClientRect() : null;
          return {
            title: document.title,
            account_connect_visible: Boolean(root),
            connect_phase: root ? root.getAttribute('data-connect-phase') : null,
            connect_action_visible: Boolean(rect && rect.width > 0 && rect.height > 0),
            connect_action_enabled: Boolean(action && !action.disabled),
            logo_visible: Boolean(logoRect && logoRect.width > 0 && logoRect.height > 0),
            logo_decoded: Boolean(logo && logo.complete && logo.naturalWidth > 0)
          };
        })()
    """
    while time.time() < deadline:
        try:
            payload = window.evaluate_js(script)
            if isinstance(payload, dict):
                last_result = payload
                if _ui_smoke_result_ok(payload):
                    break
        except Exception as exc:  # pragma: no cover - native WebView only
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.25)
    result = {
        **last_result,
        "completed": True,
        "ok": _ui_smoke_result_ok(last_result),
        "stage": "ui_verified" if _ui_smoke_result_ok(last_result) else "ui_probe_timeout",
        "error": last_error,
    }
    _write_ui_smoke_state(result_path, result)
    # The installed-app smoke is launched through LaunchServices. Closing the
    # native window lets ``open -W`` return cleanly and avoids leaving a Cocoa
    # process behind on shared macOS runners.
    destroy = getattr(window, "destroy", None)
    if callable(destroy):
        try:
            destroy()
        except Exception:  # pragma: no cover - native WebView cleanup only
            pass


def _ui_smoke_result_ok(payload: dict[str, Any]) -> bool:
    return bool(
        payload.get("account_connect_visible")
        and payload.get("connect_phase") == "choose_method"
        and payload.get("connect_action_visible")
        and payload.get("connect_action_enabled")
        and payload.get("logo_visible")
        and payload.get("logo_decoded")
    )


def parse_desktop_window_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="LarkSync 桌面窗口宿主")
    parser.add_argument("--url", required=True)
    parser.add_argument("--title", default=DEFAULT_WINDOW_TITLE)
    parser.add_argument("--width", type=int, default=DEFAULT_WINDOW_WIDTH)
    parser.add_argument("--height", type=int, default=DEFAULT_WINDOW_HEIGHT)
    parser.add_argument("--min-width", type=int, default=DEFAULT_MIN_WIDTH)
    parser.add_argument("--min-height", type=int, default=DEFAULT_MIN_HEIGHT)
    parser.add_argument("--debug-window", "--debug", dest="debug", action="store_true")
    parser.add_argument("--control-file", type=Path)
    parser.add_argument("--smoke-result", type=Path, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_desktop_window_args(argv)
    if args.smoke_result is not None:
        _write_ui_smoke_state(
            args.smoke_result,
            {"completed": False, "ok": False, "stage": "arguments_parsed"},
        )
    try:
        return run_desktop_window(
            args.url,
            title=args.title,
            width=args.width,
            height=args.height,
            min_width=args.min_width,
            min_height=args.min_height,
            debug=args.debug,
            control_file=args.control_file,
            smoke_result=args.smoke_result,
        )
    except Exception as exc:
        if args.smoke_result is not None:
            _write_ui_smoke_state(
                args.smoke_result,
                {
                    "completed": True,
                    "ok": False,
                    "stage": "desktop_exception",
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
        raise


if __name__ == "__main__":
    raise SystemExit(main())
