"""单次下载的临时清单。分页释放节点，跨页仍按原优先级和顺序处理。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

from src.services.drive_service import DriveNode
from src.services.markdown_identity import MarkdownEntry, plan_paths
from src.services.path_sanitizer import sanitize_path_segment
from src.services.sync_download_support_service import DownloadCandidate
from src.services.sync_link_service import SyncLinkItem

MIRROR_FOLDER_NAME = "_LarkSync_MD_Mirror"


class DownloadManifest:
    def __init__(self, build: Callable[[DriveNode, Path], DownloadCandidate]) -> None:
        self._build = build
        # 空文件名让 SQLite 管理临时磁盘文件，关闭即删除。仅写元数据。
        self._db = sqlite3.connect("")
        self._db.executescript("""
            PRAGMA cache_size=-1024;
            CREATE TABLE files (seq INTEGER PRIMARY KEY, node TEXT NOT NULL, directory TEXT NOT NULL,
                                token TEXT NOT NULL, shortcut INTEGER NOT NULL);
        """)
        self._sub_ids: dict[int, str] = {}
        self._markdown: dict[int, MarkdownEntry] = {}
        self._targets: dict[int, Path] = {}
        self.blocked: set[int] = set()
        self.ambiguous: set[str] = set()
        self._winners: dict[str, int] = {}
        self._duplicates: list[int] = []
        self._excluded: set[int] = set()
        self.count = 0
        self.total = 0

    def close(self) -> None:
        self._db.close()

    def on_file(self, node: DriveNode, parts: tuple[str, ...]) -> None:
        if MIRROR_FOLDER_NAME not in parts:
            self.add(node, Path(*(sanitize_path_segment(p) for p in parts)))

    def add(self, node: DriveNode, directory: Path) -> None:
        self.count += 1
        if (
            node.type in {"doc", "docx", "shortcut"}
            or node.shortcut_info
            or node.name.casefold().endswith(".md")
        ):
            item = self._build(node, directory)
            if item.target_path.suffix.casefold() == ".md":
                self._markdown[self.count] = MarkdownEntry(
                    item.effective_token,
                    item.effective_type,
                    node.name,
                    item.target_path,
                    bool(node.shortcut_info or node.via_shortcut),
                )
        self._db.execute(
            "INSERT INTO files VALUES(?,?,?,?,?)",
            (
                self.count,
                node.model_dump_json(exclude={"children"}, exclude_none=True),
                str(directory),
                (node.shortcut_info.target_token if node.shortcut_info else None) or node.token,
                int(bool(node.via_shortcut or node.shortcut_info)),
            ),
        )

    def plan_markdown(self, links: list[SyncLinkItem]) -> None:
        self._targets = plan_paths(self._markdown, links)
        self._markdown.clear()
        # Decide across the complete listing, before paging, filtering or side effects.
        # Only one direct member can own a writeable path. Two different direct
        # members, or multiple unverified shortcuts, cannot elect one by order.
        rows = self._db.execute("""
            SELECT f.seq, f.token, groups.direct FROM files f JOIN (
                SELECT token, SUM(1 - shortcut) AS direct FROM files
                GROUP BY token HAVING COUNT(*) > 1
            ) AS groups ON f.token = groups.token
            WHERE groups.direct <> 1 OR f.shortcut = 1
        """)
        for seq, token, direct in rows:
            self.blocked.add(seq)
            if direct != 1:
                self.ambiguous.add(token)

    def assign(self, seq: int, item: DownloadCandidate) -> DownloadCandidate:
        path = self._targets.get(seq)
        return replace(item, target_path=path) if path and path != item.target_path else item

    def batches(self) -> Iterator[list[tuple[int, DriveNode, Path]]]:
        rows = self._db.execute("SELECT seq,node,directory FROM files ORDER BY seq")
        while batch := rows.fetchmany(256):
            yield [(seq, DriveNode.model_validate_json(raw), Path(path)) for seq, raw, path in batch]

    def _load(self, seq: int) -> DownloadCandidate:
        raw, path = self._db.execute("SELECT node,directory FROM files WHERE seq=?", (seq,)).fetchone()
        candidate = self.assign(seq, self._build(DriveNode.model_validate_json(raw), Path(path)))
        if seq in self._sub_ids:
            return replace(candidate, export_sub_id=self._sub_ids[seq])
        return candidate

    def consider(
        self,
        seq: int,
        item: DownloadCandidate,
        included: bool,
        choose: Callable[[DownloadCandidate, DownloadCandidate], DownloadCandidate],
    ) -> None:
        # 方向和手动选择仅限制最终执行范围，不能先过滤再决定同名胜者。
        if included:
            self.total += 1
        else:
            self._excluded.add(seq)
        if item.export_sub_id:
            self._sub_ids[seq] = item.export_sub_id
        key = str(item.target_path).lower()
        previous = self._winners.get(key)
        if previous is None:
            self._winners[key] = seq
        elif choose(self._load(previous), item) is item:
            self._duplicates.append(previous)
            self._winners[key] = seq
        else:
            self._duplicates.append(seq)

    def candidates(self, *, duplicates: bool = False) -> Iterator[DownloadCandidate]:
        for seq in self._duplicates if duplicates else self._winners.values():
            if seq not in self._excluded:
                yield self._load(seq)
