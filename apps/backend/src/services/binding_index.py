"""Keep one-to-many relationships until the actual member and path are known."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from src.services.sync_link_service import SyncLinkItem


class BindingIndex:
    def __init__(self, links: Iterable[SyncLinkItem]):
        self.groups: dict[str, dict[Path, list[SyncLinkItem]]] = {}
        for link in links:
            if not link.cloud_token or link.cloud_type == "folder":
                continue
            paths = self.groups.setdefault(link.cloud_token, {})
            paths.setdefault(Path(link.local_path), []).append(link)

    def accepts(
        self,
        token: str,
        path: Path,
        kind: str,
        parent: str | None,
        shortcut: bool,
    ) -> bool:
        """No order-dependent fallback for an unconfirmed move or a changed shortcut."""
        paths = self.groups.get(token)
        if not paths:
            return True
        matches = paths.get(path, ())
        if len(matches) != 1:
            return False
        link = matches[0]
        return (
            link.cloud_type == kind
            and link.via_shortcut == shortcut
            and (not link.cloud_parent_token or not parent or link.cloud_parent_token == parent)
        )

    def unambiguous(self) -> dict[str, Path]:
        """An old listing cannot choose which of several references is canonical."""
        return {
            token: next(iter(paths))
            for token, paths in self.groups.items()
            if len(paths) == 1 and len(next(iter(paths.values()))) == 1
        }
