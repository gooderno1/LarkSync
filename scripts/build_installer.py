#!/usr/bin/env python3
"""
LarkSync 安装包构建脚本

流程：
  1. 构建前端 (npm run build)
  2. 生成托盘图标
  3. PyInstaller 打包为独立应用
  4. (可选) 生成平台安装包 (NSIS / DMG)

使用方法：
  python scripts/build_installer.py           # 仅 PyInstaller 打包
  python scripts/build_installer.py --nsis    # Windows: 额外生成 NSIS 安装包
  python scripts/build_installer.py --dmg     # macOS: 额外生成 DMG
"""

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = PROJECT_ROOT / "apps" / "frontend"
DIST_DIR = FRONTEND_DIR / "dist"
BACKEND_DIR = PROJECT_ROOT / "apps" / "backend"
TRAY_DIR = PROJECT_ROOT / "apps" / "tray"
OUTPUT_DIR = PROJECT_ROOT / "dist"
SPEC_FILE = PROJECT_ROOT / "scripts" / "larksync.spec"
NSIS_DIR = PROJECT_ROOT / "scripts" / "installer" / "nsis"
PYINSTALLER_HOOKS_DIR = PROJECT_ROOT / "scripts" / "pyinstaller_hooks"
PYPROJECT_FILE = BACKEND_DIR / "pyproject.toml"
BRANDING_DIR = PROJECT_ROOT / "assets" / "branding"
BRAND_ICON = BRANDING_DIR / "LarkSync_Logo_Icon_FullColor.png"
WINDOWS_ICON = BRANDING_DIR / "LarkSync.ico"
MACOS_ICON = BRANDING_DIR / "LarkSync.icns"
MACOS_DEV_ICON = BRANDING_DIR / "LarkSync-Dev.icns"
MACOS_ENTITLEMENTS = PROJECT_ROOT / "scripts" / "installer" / "macos" / "LarkSync.entitlements"
BUILD_BASELINE_PYTHON = (3, 14)
BUILD_BASELINE_PYTHON_LABEL = "Python 3.14.x"
BUILD_BASELINE_NODE_MAJOR = 25
BUILD_BASELINE_NODE_LABEL = "Node 25.x"
PYINSTALLER_HIDDENIMPORTS = [
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "fastapi",
    "pydantic",
    "sqlalchemy",
    "sqlalchemy.ext.asyncio",
    "sqlalchemy.dialects.sqlite",
    "greenlet",
    "aiosqlite",
    "httpx",
    "loguru",
    "watchdog",
    "pystray",
    "PIL",
    "plyer",
    "keyring",
    "webview",
    "webview.platforms",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
]


def _normalize_macos_target_arch(machine: str | None) -> str | None:
    if not machine:
        return None
    normalized = machine.strip().lower()
    if normalized in {"arm64", "aarch64"}:
        return "arm64"
    if normalized in {"x86_64", "amd64", "x64"}:
        return "x86_64"
    return normalized or None


def _default_macos_target_arch(machine: str | None = None) -> str | None:
    if sys.platform != "darwin":
        return None
    return _normalize_macos_target_arch(machine or platform.machine())


def _is_mismatched_site_packages(entry: str) -> bool:
    normalized = entry.replace("\\", "/").lower()
    version_tags = re.findall(r"python(\d{2,3})", normalized)
    current_tag = f"{sys.version_info.major}{sys.version_info.minor}"
    has_mismatch = bool(version_tags) and any(tag != current_tag for tag in version_tags)
    return has_mismatch and "site-packages" in normalized


def _sanitize_pythonpath(raw_pythonpath: str | None) -> tuple[str | None, bool]:
    """移除 PYTHONPATH 中与当前解释器版本不匹配的 site-packages。"""
    if not raw_pythonpath:
        return raw_pythonpath, False

    kept_entries: list[str] = []
    changed = False
    for entry in raw_pythonpath.split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned:
            continue
        if _is_mismatched_site_packages(cleaned):
            changed = True
            continue
        kept_entries.append(cleaned)

    if not kept_entries:
        return None, changed or bool(raw_pythonpath.strip())

    sanitized = os.pathsep.join(kept_entries)
    return sanitized, changed or sanitized != raw_pythonpath


def _sanitize_runtime_pythonpath() -> None:
    """清理当前进程与子进程环境中的不兼容 PYTHONPATH。"""
    raw_pythonpath = os.getenv("PYTHONPATH")
    sanitized, changed = _sanitize_pythonpath(raw_pythonpath)
    if changed:
        if sanitized:
            os.environ["PYTHONPATH"] = sanitized
        else:
            os.environ.pop("PYTHONPATH", None)
        print("  ! 检测到不兼容 PYTHONPATH，已为打包进程自动过滤")

    cleaned_sys_path: list[str] = []
    removed_any = False
    for entry in sys.path:
        if not isinstance(entry, str) or not entry.strip():
            cleaned_sys_path.append(entry)
            continue
        if _is_mismatched_site_packages(entry):
            removed_any = True
            continue
        cleaned_sys_path.append(entry)
    if removed_any:
        sys.path[:] = cleaned_sys_path


def _build_subprocess_env(env: dict[str, str] | None = None) -> dict[str, str]:
    runtime_env = dict(env if env is not None else os.environ)
    sanitized, changed = _sanitize_pythonpath(runtime_env.get("PYTHONPATH"))
    if not changed:
        return runtime_env
    if sanitized:
        runtime_env["PYTHONPATH"] = sanitized
    else:
        runtime_env.pop("PYTHONPATH", None)
    return runtime_env


def _configure_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _format_python_version(version_info: tuple[int, int, int] | object) -> str:
    if hasattr(version_info, "major"):
        major = int(version_info.major)  # type: ignore[attr-defined]
        minor = int(version_info.minor)  # type: ignore[attr-defined]
        micro = int(version_info.micro)  # type: ignore[attr-defined]
    else:
        major = int(version_info[0])  # type: ignore[index]
        minor = int(version_info[1])  # type: ignore[index]
        micro = int(version_info[2])  # type: ignore[index]
    return f"{major}.{minor}.{micro}"


def _read_command_version(cmd: list[str]) -> str | None:
    try:
        result = subprocess.run(
            _resolve_cmd(cmd),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for candidate in (result.stdout, result.stderr):
        text = (candidate or "").strip()
        if text:
            return text.splitlines()[0].strip()
    return None


def _validate_supported_build_python(version_info: tuple[int, int, int] | object) -> None:
    if hasattr(version_info, "major"):
        current = (int(version_info.major), int(version_info.minor))  # type: ignore[attr-defined]
    else:
        current = (int(version_info[0]), int(version_info[1]))  # type: ignore[index]
    if current == BUILD_BASELINE_PYTHON:
        return
    if os.getenv("LARKSYNC_ALLOW_UNSUPPORTED_BUILD_PYTHON", "").strip().lower() in {"1", "true", "yes", "on"}:
        print(
            "  ! 检测到非发布基线 Python，已按 LARKSYNC_ALLOW_UNSUPPORTED_BUILD_PYTHON=1 继续："
            f" 当前 {_format_python_version(version_info)}，基线 {BUILD_BASELINE_PYTHON_LABEL}"
        )
        return
    raise RuntimeError(
        "安装包构建必须使用受控解释器环境："
        f" 当前 Python {_format_python_version(version_info)}，要求 {BUILD_BASELINE_PYTHON_LABEL}。"
        " 如确需临时绕过，请显式设置 LARKSYNC_ALLOW_UNSUPPORTED_BUILD_PYTHON=1。"
    )


def _validate_supported_build_node(node_version: str | None) -> None:
    if not node_version:
        raise RuntimeError("未检测到 Node.js，请先安装受支持的构建环境。")
    match = re.search(r"v?(\d+)\.(\d+)\.(\d+)", node_version)
    if match and int(match.group(1)) == BUILD_BASELINE_NODE_MAJOR:
        return
    if os.getenv("LARKSYNC_ALLOW_UNSUPPORTED_BUILD_NODE", "").strip().lower() in {"1", "true", "yes", "on"}:
        print(
            "  ! 检测到非发布基线 Node.js，已按 LARKSYNC_ALLOW_UNSUPPORTED_BUILD_NODE=1 继续："
            f" 当前 {node_version}，基线 {BUILD_BASELINE_NODE_LABEL}"
        )
        return
    raise RuntimeError(
        "安装包构建必须使用受控 Node.js 环境："
        f" 当前 Node {node_version}，要求 {BUILD_BASELINE_NODE_LABEL}。"
        " 如确需临时绕过，请显式设置 LARKSYNC_ALLOW_UNSUPPORTED_BUILD_NODE=1。"
    )


def _collect_build_environment_summary(
    version_info: tuple[int, int, int] | object,
    *,
    python_executable: str | None = None,
) -> dict[str, str]:
    return {
        "python_version": _format_python_version(version_info),
        "python_executable": python_executable or sys.executable,
        "python_baseline": BUILD_BASELINE_PYTHON_LABEL,
        "node_version": _read_command_version(["node", "--version"]) or "未检测到",
        "node_baseline": BUILD_BASELINE_NODE_LABEL,
        "platform": platform.platform(),
    }


def _print_build_environment_summary(summary: dict[str, str]) -> None:
    print("  构建环境：")
    for label, key in (
        ("Python", "python_version"),
        ("Python 可执行文件", "python_executable"),
        ("Python 发布基线", "python_baseline"),
        ("Node.js", "node_version"),
        ("Node.js 发布基线", "node_baseline"),
        ("平台", "platform"),
    ):
        print(f"    - {label}: {summary[key]}")


def _resolve_cmd(cmd: list[str]) -> list[str]:
    if not cmd:
        return cmd
    if Path(cmd[0]).is_file():
        return cmd
    resolved = shutil.which(cmd[0])
    if not resolved and sys.platform == "win32":
        if not cmd[0].lower().endswith((".exe", ".cmd", ".bat")):
            for suffix in (".cmd", ".exe", ".bat"):
                candidate = shutil.which(f"{cmd[0]}{suffix}")
                if candidate:
                    resolved = candidate
                    break
    if resolved:
        return [resolved, *cmd[1:]]
    return cmd


def _pyinstaller_hook_paths(project_root: Path | None = None) -> list[str]:
    root = project_root or PROJECT_ROOT
    return [str(root / "scripts" / "pyinstaller_hooks")]


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    resolved_cmd = _resolve_cmd(cmd)
    runtime_env = _build_subprocess_env(env)
    print(f"  → {' '.join(resolved_cmd)}")
    result = subprocess.run(resolved_cmd, cwd=str(cwd) if cwd else None, env=runtime_env)
    if result.returncode != 0:
        print(f"  ✗ 命令失败 (exit {result.returncode})")
        sys.exit(1)


def step_build_frontend() -> None:
    print("\n[1/4] 构建前端...")
    if not (FRONTEND_DIR / "node_modules").is_dir():
        run(["npm", "install"], cwd=FRONTEND_DIR)
    run(["npm", "run", "build"], cwd=FRONTEND_DIR)
    assert DIST_DIR.is_dir(), f"前端构建产物不存在: {DIST_DIR}"
    print("  ✓ 前端构建完成")


def step_generate_icons() -> None:
    print("\n[2/4] 生成托盘图标...")
    sys.path.insert(0, str(PROJECT_ROOT))
    from apps.tray.icon_generator import (
        generate_icons,
        generate_macos_app_icon,
        generate_macos_development_app_icon,
    )
    icons = generate_icons(force=True)
    if sys.platform == "win32":
        from PIL import Image
        for state in ("idle", "syncing", "paused", "error"):
            path = icons[state]
            with Image.open(path) as icon:
                icon.save(path.with_suffix(".ico"), format="ICO")
    macos_icon = generate_macos_app_icon(force=True)
    macos_dev_icon = generate_macos_development_app_icon(force=True)
    _ensure_windows_icon()
    print(f"  ✓ 生成了 {len(icons)} 个托盘图标")
    if macos_icon:
        print(f"  ✓ macOS 应用图标: {macos_icon}")
    if macos_dev_icon:
        print(f"  ✓ macOS 测试版应用图标: {macos_dev_icon}")


def step_pyinstaller() -> None:
    print("\n[3/4] PyInstaller 打包...")

    # 确保 pyinstaller 可用
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("  安装 PyInstaller...")
        run([sys.executable, "-m", "pip", "install", "pyinstaller"])

    # 生成 spec 文件（如果不存在）
    if not SPEC_FILE.is_file():
        _generate_spec()

    # 执行打包
    env = os.environ.copy()
    env["LARKSYNC_PROJECT_ROOT"] = str(PROJECT_ROOT)
    run([
        sys.executable, "-m", "PyInstaller",
        str(SPEC_FILE),
        "--noconfirm",
        "--distpath", str(OUTPUT_DIR),
        "--workpath", str(PROJECT_ROOT / "build"),
    ], cwd=PROJECT_ROOT, env=env)

    exe_name = "LarkSync.exe" if sys.platform == "win32" else "LarkSync"
    exe_path = OUTPUT_DIR / "LarkSync" / exe_name
    if exe_path.is_file():
        size_mb = exe_path.stat().st_size / (1024 * 1024)
        print(f"  ✓ 打包完成: {exe_path} ({size_mb:.1f} MB)")
    else:
        print(f"  ✓ 打包完成: {OUTPUT_DIR / 'LarkSync'}/")


def step_platform_installer(nsis: bool = False, dmg: bool = False) -> None:
    print("\n[4/4] 生成安装包...")

    if nsis and sys.platform == "win32":
        _build_nsis()
    elif dmg and sys.platform == "darwin":
        _build_dmg()
    else:
        print("  跳过（未指定平台安装包参数）")
        print("  提示：使用 --nsis (Windows) 或 --dmg (macOS) 生成安装包")


def _generate_spec() -> None:
    """生成 PyInstaller spec 文件。"""
    print("  生成 spec 文件...")
    entry_script = _resolve_entry_script(PROJECT_ROOT)

    datas_entries: list[tuple[Path, str]] = []
    if DIST_DIR.is_dir():
        datas_entries.append((DIST_DIR, "apps/frontend/dist"))

    icons_dir = TRAY_DIR / "icons"
    if icons_dir.is_dir():
        datas_entries.append((icons_dir, "apps/tray/icons"))

    if BRANDING_DIR.is_dir():
        datas_entries.append((BRANDING_DIR, "assets/branding"))

    backend_pyproject = BACKEND_DIR / "pyproject.toml"
    if backend_pyproject.is_file():
        datas_entries.append((backend_pyproject, "apps/backend"))

    datas_lines = ",\n".join(
        f"        ('{src.as_posix()}', '{dest}')"
        for src, dest in datas_entries
    )
    hiddenimports_lines = ",\n".join(
        f"        '{module}'" for module in PYINSTALLER_HIDDENIMPORTS
    )

    spec_content = f"""# -*- mode: python ; coding: utf-8 -*-
# LarkSync PyInstaller Spec File
# 自动生成，可手动修改

import os
import platform
import sys
from pathlib import Path

block_cipher = None

def _resolve_macos_target_arch():
    if sys.platform != "darwin":
        return None
    env_value = os.getenv('LARKSYNC_MACOS_TARGET_ARCH', '').strip()
    if env_value:
        return env_value
    machine = platform.machine().strip().lower()
    if machine in ('arm64', 'aarch64'):
        return 'arm64'
    if machine in ('x86_64', 'amd64', 'x64'):
        return 'x86_64'
    return machine or None

def _resolve_project_root() -> Path:
    env_root = os.getenv('LARKSYNC_PROJECT_ROOT') or os.getenv('LARKSYNC_ROOT')
    if env_root:
        return Path(env_root).expanduser().resolve()
    try:
        return Path(__file__).resolve().parents[1]
    except NameError:
        return Path.cwd().resolve()


project_root = _resolve_project_root()
macos_entitlements = project_root / 'scripts' / 'installer' / 'macos' / 'LarkSync.entitlements'
bundle_version = os.getenv('LARKSYNC_BUNDLE_VERSION', '0.0.0').lstrip('v')
bundle_short_version = bundle_version.split('-')[0]
development_build = '-' in bundle_version
macos_icon = project_root / 'assets' / 'branding' / ({MACOS_DEV_ICON.name!r} if development_build else {MACOS_ICON.name!r})
release_channel = 'development' if development_build else 'stable'
codesign_identity = os.getenv('LARKSYNC_MACOS_CODESIGN_IDENTITY', '').strip() or None

a = Analysis(
    ['{entry_script.as_posix()}'],
    pathex=[project_root, '{BACKEND_DIR.as_posix()}'],
    binaries=[],
    datas=[
{datas_lines}
    ],
    hiddenimports=[
{hiddenimports_lines}
    ] + (['Security'] if sys.platform == 'darwin' else []),
    hookspath=[str(project_root / "scripts" / "pyinstaller_hooks")],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='LarkSync',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,  # 无终端窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=_resolve_macos_target_arch(),
    codesign_identity=codesign_identity if sys.platform == 'darwin' else None,
    entitlements_file=str(macos_entitlements) if sys.platform == 'darwin' and macos_entitlements.is_file() else None,
    icon='{WINDOWS_ICON.as_posix()}' if sys.platform == 'win32' else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='LarkSync',
)

if sys.platform == 'darwin':
    app = BUNDLE(
        coll,
        name='LarkSync.app',
        icon=str(macos_icon),
        bundle_identifier='com.larksync.app',
        info_plist={{
            'CFBundleDisplayName': 'LarkSync',
            'CFBundleName': 'LarkSync',
            'CFBundleShortVersionString': bundle_short_version,
            'CFBundleVersion': bundle_short_version,
            'LarkSyncReleaseChannel': release_channel,
            'LSApplicationCategoryType': 'public.app-category.productivity',
            'LSMinimumSystemVersion': '12.0',
            'LSUIElement': True,
            'NSHighResolutionCapable': True,
            'NSHumanReadableCopyright': 'Copyright © LarkSync contributors',
        }},
    )
"""
    SPEC_FILE.write_text(spec_content, encoding="utf-8")
    print(f"  ✓ spec 文件: {SPEC_FILE}")


def _resolve_entry_script(project_root: Path) -> Path:
    """解析 PyInstaller 入口脚本，优先使用仓库内受版本控制的 launcher。"""
    tracked_launcher = project_root / "apps" / "tray" / "launcher.py"
    if tracked_launcher.is_file():
        return tracked_launcher

    legacy_launcher = project_root / "LarkSync.pyw"
    if legacy_launcher.is_file():
        return legacy_launcher

    raise FileNotFoundError(
        f"未找到打包入口脚本：{tracked_launcher} 或 {legacy_launcher}"
    )


def _build_nsis() -> None:
    """Windows: 使用 NSIS 生成安装包。"""
    nsis_exe = shutil.which("makensis")
    if not nsis_exe and sys.platform == "win32":
        candidates = [
            r"C:\Program Files (x86)\NSIS\makensis.exe",
            r"C:\Program Files\NSIS\makensis.exe",
        ]
        for candidate in candidates:
            if Path(candidate).is_file():
                nsis_exe = candidate
                break
    if not nsis_exe:
        print("  ✗ 未找到 makensis，请安装 NSIS：https://nsis.sourceforge.io/")
        sys.exit(1)

    nsi_script = NSIS_DIR / "larksync.nsi"
    if not nsi_script.is_file():
        print(f"  ✗ 未找到 NSIS 脚本: {nsi_script}")
        print("  提示：请参考 docs/design/v0.4.0-desktop-tray-design.md 创建 NSIS 脚本")
        return
    if not (OUTPUT_DIR / "LarkSync").is_dir():
        print("  ✗ 未找到 PyInstaller 产物，请先执行 PyInstaller 打包")
        return

    version = _read_version()
    defines = [
        f"/DAPP_VERSION={_quote_define(version)}",
    ]

    run([nsis_exe, *defines, str(nsi_script)])
    output_file = OUTPUT_DIR / f"LarkSync-Setup-{version}.exe"
    if not output_file.is_file():
        print(f"  ✗ 未生成 NSIS 安装包: {output_file}")
        sys.exit(1)
    print(f"  ✓ NSIS 安装包已生成: {output_file}")


def _build_dmg() -> None:
    """macOS: 生成 DMG 安装包。"""
    create_dmg_script = PROJECT_ROOT / "scripts" / "installer" / "macos" / "create_dmg.sh"

    if not create_dmg_script.is_file():
        print(f"  ✗ 未找到 DMG 脚本: {create_dmg_script}")
        sys.exit(1)

    candidates = [
        OUTPUT_DIR / "LarkSync.app",
        OUTPUT_DIR / "LarkSync" / "LarkSync.app",
    ]
    app_bundle = next((path for path in candidates if path.is_dir()), None)
    if not app_bundle:
        print("  ✗ 未找到 .app bundle")
        for candidate in candidates:
            print(f"    - 期待路径: {candidate}")
        sys.exit(1)

    version = _read_version()
    _sign_macos_app(app_bundle)
    env = os.environ.copy()
    env["APP_VERSION"] = version
    dmg_suffix = os.getenv("LARKSYNC_MACOS_DMG_SUFFIX", "").strip()
    if dmg_suffix:
        env["APP_ARCH_SUFFIX"] = dmg_suffix
    env["APP_BUNDLE"] = str(app_bundle)
    run(["bash", str(create_dmg_script)], cwd=PROJECT_ROOT, env=env)
    dmg_name = f"LarkSync-{version}{f'-{dmg_suffix}' if dmg_suffix else ''}.dmg"
    dmg_path = OUTPUT_DIR / dmg_name
    if not dmg_path.is_file():
        raise FileNotFoundError(f"DMG 脚本未生成预期产物: {dmg_path}")
    _notarize_macos_dmg(dmg_path)
    print("  ✓ DMG 已生成")


def _sign_macos_app(app_bundle: Path) -> None:
    """对完整 App Bundle 签名并执行严格校验；无证书时使用 CI 可验证的 ad-hoc 签名。"""
    identity = os.getenv("LARKSYNC_MACOS_CODESIGN_IDENTITY", "").strip() or "-"
    command = ["codesign", "--force", "--deep", "--sign", identity]
    if identity != "-":
        command.extend(["--options", "runtime", "--timestamp"])
    if MACOS_ENTITLEMENTS.is_file():
        command.extend(["--entitlements", str(MACOS_ENTITLEMENTS)])
    command.append(str(app_bundle))
    run(command, cwd=PROJECT_ROOT)
    run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app_bundle)])


def _notarize_macos_dmg(dmg_path: Path) -> bool:
    """提交 Apple 公证并 staple；开发/PR 构建可显式不要求公证。"""
    required = os.getenv("LARKSYNC_REQUIRE_MACOS_NOTARIZATION", "").strip().lower() in {"1", "true", "yes", "on"}
    profile = os.getenv("LARKSYNC_NOTARYTOOL_PROFILE", "").strip()
    apple_id = os.getenv("APPLE_ID", "").strip()
    team_id = os.getenv("APPLE_TEAM_ID", "").strip()
    password = os.getenv("APPLE_APP_SPECIFIC_PASSWORD", "").strip()
    if profile:
        auth_args = ["--keychain-profile", profile]
    elif apple_id and team_id and password:
        auth_args = ["--apple-id", apple_id, "--team-id", team_id, "--password", password]
    else:
        if required:
            raise RuntimeError("正式 macOS 发布要求 Apple 公证凭证，但当前环境未配置。")
        print("  ! 未配置 Apple 公证凭证，跳过 notarization（仅允许开发/PR 构建）")
        return False
    run(["xcrun", "notarytool", "submit", str(dmg_path), *auth_args, "--wait"], cwd=PROJECT_ROOT)
    run(["xcrun", "stapler", "staple", str(dmg_path)], cwd=PROJECT_ROOT)
    run(["xcrun", "stapler", "validate", str(dmg_path)], cwd=PROJECT_ROOT)
    return True


def _read_version() -> str:
    env_version = os.getenv("LARKSYNC_VERSION")
    if env_version:
        return env_version
    if not PYPROJECT_FILE.is_file():
        return "0.0.0"
    try:
        content = PYPROJECT_FILE.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        content = PYPROJECT_FILE.read_text(encoding="utf-8-sig")
    match = re.search(r'^version\s*=\s*"([^"]+)"', content, re.MULTILINE)
    if not match:
        return "0.0.0"
    return match.group(1)


def _quote_define(value: str) -> str:
    if " " in value or "\t" in value:
        return f'"{value}"'
    return value


def _ensure_windows_icon() -> None:
    """生成 Windows 使用的 .ico 图标。"""
    if WINDOWS_ICON.is_file():
        return
    if not BRAND_ICON.is_file():
        return
    try:
        from PIL import Image
    except ImportError:
        return
    img = Image.open(str(BRAND_ICON)).convert("RGBA")
    size = 256
    img = img.resize((size, size), Image.LANCZOS)
    WINDOWS_ICON.parent.mkdir(parents=True, exist_ok=True)
    img.save(
        str(WINDOWS_ICON),
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )


def main() -> None:
    _configure_output()
    _sanitize_runtime_pythonpath()
    _validate_supported_build_python(sys.version_info)
    summary = _collect_build_environment_summary(sys.version_info, python_executable=sys.executable)
    _validate_supported_build_node(summary["node_version"])
    parser = argparse.ArgumentParser(description="LarkSync 安装包构建工具")
    parser.add_argument("--nsis", action="store_true", help="Windows: 生成 NSIS 安装包")
    parser.add_argument("--dmg", action="store_true", help="macOS: 生成 DMG 安装包")
    parser.add_argument("--skip-frontend", action="store_true", help="跳过前端构建")
    args = parser.parse_args()

    print("=" * 50)
    print("  LarkSync 安装包构建")
    print("=" * 50)
    _print_build_environment_summary(summary)
    os.environ["LARKSYNC_BUNDLE_VERSION"] = _read_version()

    if not args.skip_frontend:
        step_build_frontend()
    step_generate_icons()
    step_pyinstaller()
    step_platform_installer(nsis=args.nsis, dmg=args.dmg)
    run([sys.executable, str(PROJECT_ROOT / "scripts" / "build_agent_bundle.py"),
         "--version", _read_version(), "--output-dir", str(OUTPUT_DIR)], cwd=PROJECT_ROOT)

    print("\n" + "=" * 50)
    print("  构建完成！")
    print(f"  产物目录: {OUTPUT_DIR / 'LarkSync'}")
    print("=" * 50)


if __name__ == "__main__":
    main()
