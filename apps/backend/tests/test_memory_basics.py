import subprocess
import sys
from pathlib import Path

import pytest

from src.core.account_context import account_scope
from src.db.session import get_session_maker, init_db
from src.services.sync_link_service import SyncLinkService
from src.services.watcher import DebounceFilter, IgnoreRegistry


def test_tray_import_without_backend_graph():
    result = subprocess.run(
        [sys.executable, "-c", """
from apps.tray import tray_app
import sys
assert tray_app._extract_installer_version('LarkSync-Setup-v1.2.0.exe') == 'v1.2.0'
assert not {'src.services', 'sqlalchemy', 'pydantic', 'fastapi', 'PIL.Image'} & sys.modules.keys()
"""], cwd=Path(__file__).resolve().parents[3], check=False,
    )
    assert result.returncode == 0


def test_watcher_reclaims_old_paths_but_keeps_live_windows():
    debounce = DebounceFilter()
    ignore = IgnoreRegistry()
    for i in range(5000):
        debounce.should_emit(str(i), now=0)
        ignore.add(str(i), now=0)
    ignore.add("long", ttl_seconds=120, now=0)
    assert debounce.should_emit("new", now=60)
    assert not debounce.should_emit("new", now=61)
    assert ignore.is_ignored("long", now=61)
    assert len(debounce._last_seen) == len(ignore._entries) == 1


@pytest.mark.asyncio
async def test_batched_links_preserve_fields_and_account(tmp_path):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'links.db').as_posix()}"
    engine = await init_db(url)
    service = SyncLinkService(get_session_maker(url))
    try:
        for account in ("first", "second"):
            with account_scope(account):
                for n in range(7):
                    await service.upsert_link(str(n), f"{account}{n}", "file", "task",
                                              updated_at=100.0, local_hash=str(n), local_size=n)
        with account_scope("first"):
            items = [item async for item in service.iter_by_task("task", batch_size=2)]
            assert len(items) == 7
            assert all(i.account_id == "first" and i.cloud_token == f"first{i.local_size}"
                       and i.local_hash == str(i.local_size) for i in items)
            assert items == await service.list_by_task("task")
            signatures = [row async for row in service.iter_local_signatures("task", batch_size=2)]
            assert signatures == [(i.local_path, i.local_size, i.local_mtime, i.local_hash) for i in items]
    finally:
        await engine.dispose()
