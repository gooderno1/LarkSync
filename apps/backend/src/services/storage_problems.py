"""A read-only, account-scoped view over existing problem evidence, before pagination."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import ProblemRecord, SyncRunEvent
from src.services.upload_limits import PENDING_CREATE, QUOTA, diagnostic_code


@dataclass
class StorageView:
    bucket: str
    counts: dict[str, int] = field(default_factory=dict)

    async def predicate(self, session: AsyncSession, filters: list, total: int):
        # A file can have separate HTTP and create-protection problems. Never collapse
        # another task, an unproven intent, or an unrelated error on that file.
        rows = await session.execute(
            select(
                ProblemRecord.id, ProblemRecord.task_id, ProblemRecord.object_key,
                SyncRunEvent.path, SyncRunEvent.timestamp, SyncRunEvent.message,
            ).join(SyncRunEvent, SyncRunEvent.id == ProblemRecord.latest_event_id).where(
                *filters, ProblemRecord.state.in_(("open", "in_progress", "waiting")),
                ProblemRecord.operation_family == "upload", ProblemRecord.object_kind == "sync_object",
                SyncRunEvent.account_id == ProblemRecord.account_id, SyncRunEvent.task_id == ProblemRecord.task_id,
                SyncRunEvent.status == "failed",
            )
        )
        causes: dict[tuple[str, str, str], tuple[float, str, str]] = {}
        pending: list[tuple[tuple[str, str, str], float, str]] = []
        for problem_id, task, key, path, stamp, message in rows:
            identity = task, key, path
            code = diagnostic_code(message or "")
            if code is not None:
                group = "quota" if code == QUOTA else "size"
                latest = causes.get(identity)
                if not latest or stamp > latest[0]:
                    causes[identity] = stamp, group, problem_id
            elif message == PENDING_CREATE:
                pending.append((identity, stamp, problem_id))

        grouped = {"quota": [], "size": []}
        for _, group, problem_id in causes.values():
            grouped[group].append(problem_id)
        linked = [pid for key, stamp, pid in pending if key in causes and stamp >= causes[key][0]]
        combined = grouped["quota"] + grouped["size"] + linked
        self.counts = dict(
            all=total, other=total - len(combined), quota=len(grouped["quota"]),
            size=len(grouped["size"]), related=len(linked),
        )
        if self.bucket == "all":
            return None
        ids = combined if self.bucket == "other" else grouped[self.bucket]
        # Bind one JSON parameter instead of a variable per file, even above SQLite's bind limit.
        values = func.json_each(json.dumps(ids)).table_valued("value")
        selected = ProblemRecord.id.in_(select(values.c.value))
        return ~selected if self.bucket == "other" else selected
