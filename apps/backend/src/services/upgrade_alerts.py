"""Retire v1.3.0 false alarms without manufacturing any successful transfer."""

from __future__ import annotations

import time
from collections.abc import Callable

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.db.models import NotificationRecord as Notice
from src.db.models import ProblemOccurrence as Occurrence
from src.db.models import ProblemRecord as Problem
from src.db.models import SyncLink as Link
from src.db.models import SyncRunEvent as Event
from src.db.models import SyncTask as Task
from src.services.docx_revision import parse_revision

PENDING = "旧文档尚未核对，请在任务详情的「文件与版本」中核对"
SHARED = "同一云端对象已绑定其他路径，保留原映射，请核对改名或快捷方式"


async def settle_notifications(session: AsyncSession) -> None:
    """A resolved problem is no longer an actionable unread error. Keep its audit trail."""
    matched = (
        select(Problem.id)
        .where(
            Problem.id == Notice.source_id,
            Problem.account_id == Notice.account_id,
            Problem.task_id == Notice.task_id,
            Problem.state == "resolved",
            Problem.resolved_at.is_not(None),
            Problem.resolution_verification.is_not(None),
        )
        .exists()
    )
    where = (
        Notice.read_at.is_(None),
        Notice.category == "sync_error",
        Notice.source_kind == "problem",
        matched,
    )
    if await session.scalar(select(Notice.id).where(*where).limit(1)) is not None:
        await session.execute(
            update(Notice)
            .where(*where)
            .values(read_at=time.time())
            .execution_options(synchronize_session=False)
        )


def _entire_history_matches():
    """The old classifier could merge unrelated failures into the same fingerprint."""
    event = aliased(Event)
    total = (
        select(func.count())
        .select_from(Occurrence)
        .where(Occurrence.problem_id == Problem.id)
        .correlate(Problem)
        .scalar_subquery()
    )
    proven = (
        select(func.count())
        .select_from(Occurrence)
        .join(event, event.id == Occurrence.event_id)
        .where(
            Occurrence.problem_id == Problem.id,
            Occurrence.account_id == Problem.account_id,
            Occurrence.source_kind == "sync_event",
            Occurrence.source_id == event.id,
            Occurrence.occurred_at == event.timestamp,
            Occurrence.run_id.is_not_distinct_from(event.run_id),
            event.account_id == Problem.account_id,
            event.task_id == Problem.task_id,
            event.status == "failed",
            event.path == Event.path,
            event.message == Event.message,
            event.timestamp.between(Problem.first_seen_at, Problem.last_seen_at),
        )
        .correlate(Problem, Event)
        .scalar_subquery()
    )
    latest = (
        select(Occurrence.id)
        .where(Occurrence.problem_id == Problem.id, Occurrence.event_id == Problem.latest_event_id)
        .correlate(Problem)
        .exists()
    )
    return (Problem.occurrence_count > 0, total == Problem.occurrence_count, proven == total, latest)


async def reclassify_upgrade_alerts(
    session: AsyncSession, normalize: Callable[[str, str | None], tuple[str, str]]
) -> int:
    """Only a complete chain from problem through occurrences to an existing binding qualifies."""
    other = aliased(Link)
    shared = (
        select(other.local_path)
        .where(
            other.account_id == Link.account_id,
            other.task_id == Link.task_id,
            other.cloud_token == Link.cloud_token,
            other.cloud_type == Link.cloud_type,
            other.local_path != Link.local_path,
        )
        .exists()
    )
    stmt = (
        select(Problem, Event, Task.local_path, Link, shared)
        .join(Event, Event.id == Problem.latest_event_id)
        .join(Task, Task.id == Problem.task_id)
        .join(Link, (Link.local_path == Event.path) & (Link.account_id == Problem.account_id))
        .where(
            Problem.state == "open",
            Problem.object_kind == "sync_object",
            Problem.resolution_verification.is_(None),
            Problem.ignored_at.is_(None),
            Problem.resolved_at.is_(None),
            Problem.last_seen_at == Event.timestamp,
            Problem.latest_run_id.is_not_distinct_from(Event.run_id),
            Event.status == "failed",
            Event.message.in_((PENDING, SHARED)),
            Event.task_id == Task.id,
            Link.task_id == Task.id,
            Link.cloud_token != "",
            Task.account_id == Problem.account_id,
            Event.account_id == Problem.account_id,
            *_entire_history_matches(),
        )
    )
    await session.flush()
    if not await session.scalar(stmt.with_only_columns(Problem.id).limit(1)):
        return 0
    # SQLite serializes writers. Take the writer slot before checking evidence,
    # so a new failure, a user action or a rebind cannot race the correction.
    await session.execute(update(Problem).where(False).values(state="open"))
    count = 0
    for problem, event, root, link, is_shared in await session.execute(stmt):
        display, key = normalize(event.path, root)
        if (display, key) != (problem.object_path, problem.object_key):
            continue
        if problem.operation_family != (
            "diagnostic" if problem.category == "system" else problem.category
        ):
            continue
        if event.message == PENDING and problem.category in {"upload", "download", "system"}:
            if link.cloud_type not in {"doc", "docx"} or not (
                link.review_pending or parse_revision(link.cloud_revision)
            ):
                continue
            reason = "pending_review_reclassified"
        elif event.message == SHARED and problem.category in {"upload", "download"} and is_shared:
            reason = "shared_binding_reclassified"
        else:
            continue
        problem.state = "resolved"
        problem.resolved_at = time.time()
        problem.resolution_verification = reason
        # No last_good_at, success event, or transfer: the review is still independent.
        count += 1
    return count
