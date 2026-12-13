"""仅解析文件名，托盘与更新服务共用。"""
from __future__ import annotations

import re
from pathlib import Path

_INSTALLER_VERSION_RE = re.compile(
    r"LarkSync(?:-Setup)?-(v?\d+\.\d+\.\d+(?:-dev\.\d+)?)(?:-[A-Za-z0-9_]+)?\.(?:exe|dmg)$",
    re.IGNORECASE,
)


def extract_installer_version(path: str | None) -> str | None:
    if not path:
        return None
    name = Path(str(path)).name
    match = _INSTALLER_VERSION_RE.search(name)
    if not match:
        return None
    version = match.group(1)
    return version if version.startswith("v") else f"v{version}"
