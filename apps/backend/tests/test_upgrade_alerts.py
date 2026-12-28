"""Upgrade corrections must never authorize a sync or hide a different error."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from src.db.models import (
    LEGACY_ACCOUNT_ID,
    NotificationRecord,
    ProblemOccurrence,
    ProblemRecord,
    ProblemRecoveryFact,
    SyncLink,
    SyncRun,
    SyncRunEvent,
)
from src.services.problem_service import ProblemService
from src.services.sync_event_store import SyncEventRecord
from test_problem_service import _build_services, _insert_task

PENDING = "旧文档尚未核对，请在任务详情的「文件与版本」中核对"
SHARED = "同一云端对象已绑定其他路径，保留原映射，请核对改名或快捷方式"
FILE = "D:/Work/Marketing/f.md"


def event(at, message=PENDING, status="failed", run_id="run"):
    return SyncEventRecord(
        timestamp=at,
        task_id="task-1",
        task_name="test",
        status=status,
        path=FILE,
        message=message,
        run_id=run_id,
    )


async def setup(tmp_path, *, shared=False, messages=None):
    sessions, source, service = await _build_services(tmp_path)
    await _insert_task(sessions)
    async with sessions() as db:
        db.add(
            SyncRun(
                run_id="run",
                task_id="task-1",
                state="failed",
                trigger_source="scheduled_download" if shared else "scheduled_upload",
                started_at=1.0,
                finished_at=20.0,
                last_event_at=20.0,
                created_at=1.0,
                updated_at=20.0,
            )
        )
        await db.commit()
    messages = messages or [SHARED if shared else PENDING] * 2
    await source.append_batch([event(10.0 + i, msg) for i, msg in enumerate(messages)])
    # No matching binding yet. Simulates the original v1.3.0 classifier.
    await service.refresh_sources()
    async with sessions() as db:
        problem = (await db.scalars(select(ProblemRecord))).one()
        assert problem.state == "open"
    return sessions, source, problem.id


def link(shared=False, **kw):
    return SyncLink(
        **(
            {
                "task_id": "task-1",
                "local_path": FILE,
                "cloud_type": "file" if shared else "docx",
                "review_pending": not shared,
                "cloud_token": "d",
            }
            | kw
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
async def test_reclassifies_only_a_provenance_complete_old_warning_and_notifies_on_reopen(
    tmp_path, shared
):
    sessions, source, pid = await setup(tmp_path, shared=shared)
    async with sessions() as db:
        db.add(link(shared))
        if shared:
            db.add(link(True, local_path=FILE + "other"))
        for i, overrides in enumerate(
            (
                dict(account_id="other"),
                dict(task_id="another"),
                dict(source_kind="version"),
                dict(category="other"),
            )
        ):
            db.add(
                NotificationRecord(
                    **(
                        {
                            "id": f"n{i}",
                            "account_id": LEGACY_ACCOUNT_ID,
                            "category": "sync_error",
                            "source_kind": "problem",
                            "task_id": "task-1",
                            "source_id": pid,
                            "title": "old",
                            "body": "test",
                            "created_at": 3.0,
                        }
                        | overrides
                    )
                )
            )
        await db.commit()
    service = ProblemService(sessions)
    for _ in range(2):
        await service.initialize_live_cursor()
        await service.refresh_sources()
    async with sessions() as db:
        p = await db.get(ProblemRecord, pid)
        assert p.state == "resolved"
        assert p.resolution_verification == (
            "shared_binding_reclassified" if shared else "pending_review_reclassified"
        )
        assert p.last_good_at is None and p.resolved_by_event_id is None
        assert p.occurrence_count == 2
        for model in (ProblemOccurrence, SyncRunEvent):
            assert await db.scalar(select(func.count()).select_from(model)) == 2
        assert not await db.scalar(select(ProblemRecoveryFact))
        assert (await db.get(SyncLink, (LEGACY_ACCOUNT_ID, FILE))).review_pending == (not shared)
        assert (await db.get(SyncRun, "run")).state == "failed"
        notes = (await db.scalars(select(NotificationRecord))).all()
        assert {n.id for n in notes if n.read_at is None} == {"n0", "n1", "n2", "n3"}
        assert sum(n.read_at is not None for n in notes) == 1
    await source.append_batch(
        [event(30.0, "unrelated write error"), event(31.0, "verified", "reviewed")]
    )
    await service.refresh_sources()
    async with sessions() as db:
        p = await db.get(ProblemRecord, pid)
        assert p.state == "open"
        assert p.occurrence_count == 3
        assert (
            await db.scalar(
                select(func.count())
                .select_from(NotificationRecord)
                .where(NotificationRecord.read_at.is_(None))
            )
            == 5
        )
    await source.append_batch([event(40.0, "done", "downloaded" if shared else "uploaded")])
    await service.refresh_sources()
    async with sessions() as db:
        assert (await db.get(ProblemRecord, pid)).state == "resolved"
        assert (
            await db.scalar(
                select(func.count())
                .select_from(NotificationRecord)
                .where(NotificationRecord.read_at.is_(None))
            )
            == 4
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "mixed",
        "missing",
        "time",
        "path",
        "wrong_identity",
        "manually_restored",
        "ignored",
        "in_progress",
        "waiting",
        "wrong_task",
        "wrong_account",
        "unproven",
        "other_type",
        "trailing",
        "alias_other_account",
        "alias_other_task",
        "alias_unique",
        "alias_other_type",
    ],
)
async def test_unknown_partial_mixed_or_user_managed_evidence_stays_visible(tmp_path, case):
    shared = case.startswith("alias")
    msgs = {"mixed": ["upload error", PENDING], "trailing": [PENDING + " 额外错误", PENDING]}
    sessions, _, pid = await setup(tmp_path, shared=shared, messages=msgs.get(case))
    async with sessions() as db:
        p = await db.get(ProblemRecord, pid)
        opts = {
            "wrong_account": dict(account_id="other"),
            "wrong_task": dict(task_id="other"),
            "unproven": dict(review_pending=False),
            "other_type": dict(cloud_type="file"),
        }
        db.add(link(shared, **opts.get(case, {})))
        if case in ("ignored", "in_progress", "waiting"):
            p.state = case
        if case == "manually_restored":
            p.resolution_verification = case
        if case == "missing":
            await db.delete((await db.scalars(select(ProblemOccurrence))).first())
        if case == "time":
            p.last_seen_at += 1
        if case == "path":
            p.object_path = "unrelated.md"
        if case == "wrong_identity":
            p.object_key = "unrelated.md"
        if case == "alias_other_account":
            db.add(link(True, local_path=FILE + "2", account_id="other"))
        if case == "alias_other_task":
            db.add(link(True, local_path=FILE + "2", task_id="other"))
        if case == "alias_other_type":
            db.add(link(True, local_path=FILE + "2", cloud_type="docx"))
        before = p.state
        await db.commit()
    service = ProblemService(sessions)
    await service.initialize_live_cursor()
    await service.refresh_sources()
    async with sessions() as db:
        assert (await db.get(ProblemRecord, pid)).state == before
        assert (await db.scalar(select(NotificationRecord))).read_at is None


@pytest.mark.asyncio
async def test_replay_reclassifies_before_new_rows_can_raise_a_stale_alert(tmp_path):
    sessions, source, service = await _build_services(tmp_path)
    await _insert_task(sessions)
    async with sessions() as db:
        db.add(link())
        await db.commit()
    await service.initialize_live_cursor()
    await source.append_batch([event(10.0, run_id=None)])
    await service.backfill_sources()
    async with sessions() as db:
        assert (
            await db.scalar(select(ProblemRecord))
        ).resolution_verification == "pending_review_reclassified"
        assert (await db.scalar(select(NotificationRecord))).read_at is not None


@pytest.mark.asyncio
async def test_later_review_recovers_only_its_own_failure_not_a_transfer(tmp_path):
    sessions, source, service = await _build_services(tmp_path)
    await _insert_task(sessions)
    await source.append_batch(
        [
            event(10, "上传失败"),
            event(11, "历史核对读取失败 · network"),
            event(12, "核对已完成", "reviewed"),
        ]
    )
    await service.refresh_sources()
    async with sessions() as db:
        rows = (await db.scalars(select(ProblemRecord))).all()
        assert {(row.operation_family, row.state) for row in rows} == {
            ("review", "resolved"),
            ("upload", "open"),
        }
        review = next(row for row in rows if row.operation_family == "review")
        assert review.resolution_verification == "review_completed" and review.last_good_at == 12
        assert (
            await db.scalar(
                select(func.count())
                .select_from(NotificationRecord)
                .where(NotificationRecord.read_at.is_(None))
            )
            == 1
        )


@pytest.mark.asyncio
async def test_review_verification_label_is_retained_during_replay(tmp_path):
    sessions, source, service = await _build_services(tmp_path)
    await _insert_task(sessions)
    await source.append_batch([event(12, "核对已完成", "reviewed")])
    await service.refresh_sources()
    async with sessions() as db:
        recovery = (await db.scalars(select(ProblemRecoveryFact))).one()
        assert await service._recovery_verification(db, recovery) == "review_completed"
