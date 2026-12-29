from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass

from loguru import logger
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.db.models import SyncLink, SyncBlockState, SyncRun, SyncRunEvent
from src.services.sync_event_store import SyncEventRecord
from src.services.sync_run_event_service import SyncRunEventService
from src.db.session import get_session_maker
from src.core.account_context import current_account_id
from src.db.models import LEGACY_ACCOUNT_ID


@dataclass
class SyncLinkItem:
    local_path: str
    cloud_token: str
    cloud_type: str
    task_id: str
    updated_at: float
    cloud_parent_token: str | None = None
    local_hash: str | None = None
    local_size: int | None = None
    local_mtime: float | None = None
    cloud_revision: str | None = None
    cloud_mtime: float | None = None
    local_resource_signature: str | None = None
    resource_sync_revision: str | None = None
    placeholder_refresh_revision: str | None = None
    account_id: str = LEGACY_ACCOUNT_ID
    cloud_name: str | None = None
    review_pending: bool = False
    via_shortcut: bool = False
    pair_role: str | None = None
    pair_path: str | None = None
    origin_hash: str | None = None
    review_checked_at: float | None = None
    review_seen_mtime: float | None = None
    review_result: str | None = None

    @property
    def publication_pending(self) -> bool:
        # The existing "adopt local" transaction clears both fields atomically.
        # A body hash alone says nothing about the resources the user chose.
        return (self.cloud_type in {"doc", "docx"} and not self.review_pending
                and self.resource_sync_revision == "" and self.local_mtime == 0)

    @property
    def protected_binding(self) -> bool:
        return self.pair_role in {"retained", "undo_active", "undo_retained", "receiving", "creating"}


async def stream_task_links(service: SyncLinkService, task_id: str) -> AsyncIterator[SyncLinkItem]:
    """新接口不吞掉中途失败。保留仅实现 list_by_task 的旧数据源。"""
    if hasattr(service, "iter_by_task"):
        async for link in service.iter_by_task(task_id):
            yield link
    else:
        for link in await service.list_by_task(task_id):
            yield link


async def stream_local_signatures(
    service: SyncLinkService, task_id: str,
) -> AsyncIterator[tuple[str, int | None, float | None, str | None]]:
    if hasattr(service, "iter_local_signatures"):
        async for signature in service.iter_local_signatures(task_id):
            yield signature
    else:
        async for link in stream_task_links(service, task_id):
            yield link.local_path, link.local_size, link.local_mtime, None if link.review_pending else link.local_hash


class SyncLinkService:
    def __init__(
        self, session_maker: async_sessionmaker[AsyncSession] | None = None
    ) -> None:
        self._session_maker = session_maker

    @staticmethod
    def _account_id() -> str:
        return current_account_id() or LEGACY_ACCOUNT_ID

    async def upsert_link(
        self,
        local_path: str,
        cloud_token: str,
        cloud_type: str,
        task_id: str,
        updated_at: float | None = None,
        cloud_parent_token: str | None = None,
        local_hash: str | None = None,
        local_size: int | None = None,
        local_mtime: float | None = None,
        cloud_revision: str | None = None,
        cloud_mtime: float | None = None,
        local_resource_signature: str | None = None,
        resource_sync_revision: str | None = None,
        placeholder_refresh_revision: str | None = None,
        cloud_name: str | None = None,
        review_pending: bool | None = None,
        via_shortcut: bool | None = None,
        expected_pending: SyncLinkItem | None = None,
        review_receipt: SyncEventRecord | None = None,
    ) -> SyncLinkItem:
        session_maker = self._session_maker or get_session_maker()
        updated_at = updated_at if updated_at is not None else time.time()
        try:
            async with session_maker() as session:
                account_id = self._account_id()
                if expected_pending is not None:
                    # Take the SQLite writer slot and compare the whole observed
                    # binding in the same transaction as baseline + block changes.
                    from src.services.file_workspace import IdentityChanged

                    current = await session.execute(
                        update(SyncLink).where(
                            SyncLink.account_id == account_id, SyncLink.local_path == local_path,
                            SyncLink.task_id == task_id, SyncLink.cloud_token == cloud_token,
                            SyncLink.cloud_type == cloud_type, SyncLink.review_pending.is_(True),
                        ).values(review_pending=True)
                    )
                    if current.rowcount != 1:
                        raise IdentityChanged("提交时历史映射已变化，保留现状")
                record = await session.get(SyncLink, (account_id, local_path))
                if expected_pending is not None and (not record or self._to_item(record) != expected_pending):
                    raise IdentityChanged("提交时基线已变化，保留现状")
                if record:
                    if record.pair_role and (
                        record.cloud_token != cloud_token or record.cloud_type != cloud_type
                        or record.task_id != task_id or self._to_item(record).protected_binding
                    ):
                        raise RuntimeError("协作关系已保护，拒绝改绑或写入保留版本")
                    if record.review_pending and (record.cloud_token != cloud_token or record.cloud_type != cloud_type):
                        raise RuntimeError("历史映射尚未核对，拒绝更换已绑定对象")
                    if cloud_name is not None or record.cloud_token != cloud_token:
                        record.cloud_name = cloud_name
                    if via_shortcut is not None:
                        record.via_shortcut = via_shortcut
                    if review_pending is not None or record.task_id != task_id:
                        record.review_checked_at = record.review_seen_mtime = record.review_result = None
                    if record.review_pending and review_pending is False:
                        # Never allow pre-upgrade local block hashes to acknowledge a write.
                        await session.execute(delete(SyncBlockState).where(
                            SyncBlockState.account_id==account_id,
                            SyncBlockState.local_path==local_path,
                            SyncBlockState.cloud_token==cloud_token,
                        ))
                    if review_pending is not None:
                        record.review_pending = review_pending
                    record.cloud_token = cloud_token
                    record.cloud_type = cloud_type
                    record.task_id = task_id
                    record.updated_at = updated_at
                    if cloud_parent_token is not None:
                        record.cloud_parent_token = cloud_parent_token
                    if local_hash is not None:
                        record.local_hash = local_hash
                    if local_size is not None:
                        record.local_size = local_size
                    if local_mtime is not None:
                        record.local_mtime = local_mtime
                    if cloud_revision is not None:
                        record.cloud_revision = cloud_revision
                    if cloud_mtime is not None:
                        record.cloud_mtime = cloud_mtime
                    if local_resource_signature is not None or resource_sync_revision is not None:
                        record.local_resource_signature = local_resource_signature
                    if resource_sync_revision is not None:
                        record.resource_sync_revision = resource_sync_revision
                    if placeholder_refresh_revision is not None:
                        record.placeholder_refresh_revision = placeholder_refresh_revision
                else:
                    session.add(
                        SyncLink(
                            account_id=account_id,
                            local_path=local_path,
                            cloud_token=cloud_token,
                            cloud_type=cloud_type,
                            task_id=task_id,
                            updated_at=updated_at,
                            cloud_parent_token=cloud_parent_token,
                            local_hash=local_hash,
                            local_size=local_size,
                            local_mtime=local_mtime,
                            cloud_revision=cloud_revision,
                            cloud_mtime=cloud_mtime,
                            local_resource_signature=local_resource_signature,
                            resource_sync_revision=resource_sync_revision,
                            placeholder_refresh_revision=placeholder_refresh_revision,
                            cloud_name=cloud_name,
                            review_pending=bool(review_pending),
                            via_shortcut=bool(via_shortcut),
                        )
                    )
                if record:
                    cloud_name, review_pending = record.cloud_name, record.review_pending
                    via_shortcut = record.via_shortcut
                    pair = record.pair_role, record.pair_path, record.origin_hash
                if review_receipt is not None:
                    if (not expected_pending or review_pending or
                            review_receipt.account_id != self._account_id() or
                            review_receipt.task_id != task_id or review_receipt.path != local_path or
                            review_receipt.status != "reviewed"):
                        raise ValueError("核对凭据与映射不匹配")
                    session.add(SyncRunEvent(**SyncRunEventService.row_from_record(review_receipt)))
                await session.commit()
        except SQLAlchemyError:
            logger.exception("同步映射写入失败，未确认同步: {}", local_path)
            raise
        return SyncLinkItem(
            account_id=self._account_id(),
            local_path=local_path,
            cloud_token=cloud_token,
            cloud_type=cloud_type,
            task_id=task_id,
            updated_at=updated_at,
            cloud_parent_token=cloud_parent_token,
            local_hash=local_hash,
            local_size=local_size,
            local_mtime=local_mtime,
            cloud_revision=cloud_revision,
            cloud_mtime=cloud_mtime,
            local_resource_signature=local_resource_signature,
            resource_sync_revision=resource_sync_revision,
            placeholder_refresh_revision=placeholder_refresh_revision,
            cloud_name=cloud_name,
            review_pending=bool(review_pending),
            via_shortcut=bool(via_shortcut),
            pair_role=pair[0] if record else None,
            pair_path=pair[1] if record else None,
            origin_hash=pair[2] if record else None,
        )

    async def commit_pair(
        self,
        expected: tuple[SyncLinkItem, SyncLinkItem | None],
        changed: tuple[SyncLinkItem, SyncLinkItem],
    ) -> None:
        """Compare and exchange both endpoints together. Never carry old Docx block hashes across paths."""
        maker = self._session_maker or get_session_maker()
        account = self._account_id()
        if (changed[0].local_path == changed[1].local_path
                or changed[0].cloud_token == changed[1].cloud_token
                or {v.cloud_type for v in changed} != {"docx", "file"}):
            raise RuntimeError("文件关系不完整")
        async with maker() as session:
            async with session.begin():
                # SQLite must reserve the writer before checking either endpoint.
                from sqlalchemy import text
                await session.execute(text("BEGIN IMMEDIATE"))
                for previous, next_link in zip(expected, changed, strict=True):
                    if next_link.account_id != account or next_link.task_id != expected[0].task_id:
                        raise RuntimeError("任务或账号已变化")
                    record = await session.get(SyncLink, (account, next_link.local_path))
                    if (self._to_item(record) if record else None) != previous:
                        raise RuntimeError("协作映射已变化，请重新核对")
                    await session.execute(delete(SyncBlockState).where(
                        SyncBlockState.account_id == account,
                        SyncBlockState.local_path == next_link.local_path,
                    ))
                    if record is None:
                        session.add(SyncLink(**asdict(next_link)))
                    else:
                        for field, value in asdict(next_link).items():
                            setattr(record, field, value)

    async def get_by_local_path(self, local_path: str) -> SyncLinkItem | None:
        session_maker = self._session_maker or get_session_maker()
        try:
            async with session_maker() as session:
                record = await session.get(
                    SyncLink, (self._account_id(), local_path)
                )
                if not record:
                    return None
                return self._to_item(record)
        except SQLAlchemyError:
            logger.exception("同步映射读取失败，阻止重新创建: {}", local_path)
            raise

    async def historical_upload_refusal(
        self, *, account: str, task_id: str, path: str, started: float,
    ) -> int | None:
        """Match one legacy create intent with one terminal event in its own upload run."""
        from src.services.upload_limits import PENDING_CREATE, legacy_refusal

        if account != self._account_id():
            return None
        maker = self._session_maker or get_session_maker()
        async with maker() as session:
            if await session.get(SyncLink, (account, path)) is not None:
                return None
            events = (await session.execute(
                select(SyncRunEvent, SyncRun).outerjoin(SyncRun, SyncRunEvent.run_id == SyncRun.run_id).where(
                    SyncRunEvent.account_id == account, SyncRunEvent.task_id == task_id, SyncRunEvent.path == path,
                    SyncRunEvent.timestamp >= started,
                    # Only the exact later protection notice represents no remote write.
                    or_(
                        SyncRunEvent.timestamp <= started + 30,
                        SyncRunEvent.status != "failed",
                        SyncRunEvent.message.is_(None),
                        SyncRunEvent.message != PENDING_CREATE,
                    ),
                ).limit(2)
            )).all()
        if len(events) != 1:
            return None
        event, run = events[0]
        if (
            not run or run.account_id != account or run.task_id != task_id
            or run.trigger_source != "scheduled_upload" or run.state != "failed" or not run.finished_at
            or not run.started_at <= started <= event.timestamp <= run.finished_at
            or event.timestamp > started + 30
            or event.status != "failed"
        ):
            return None
        return legacy_refusal(event.message or "")

    async def object_bindings(self, task_id: str, token: str) -> list[SyncLinkItem]:
        """All historical paths for this object, within one account and task."""
        return await self.bindings_for_objects(task_id, {token})

    async def bindings_for_objects(self, task_id: str, tokens: set[str]) -> list[SyncLinkItem]:
        """Confirm the target and its ancestors in one account-scoped lookup."""
        maker = self._session_maker or get_session_maker()
        async with maker() as session:
            records = await session.scalars(select(SyncLink).where(
                SyncLink.account_id == self._account_id(), SyncLink.task_id == task_id,
                SyncLink.cloud_token.in_(tokens),
            ))
            return [self._to_item(row) for row in records]

    async def shared_bindings(self, task_id: str) -> list[SyncLinkItem]:
        """Items for an informational view only. The token never leaves the service layer."""
        scope = (
            SyncLink.account_id == self._account_id(),
            SyncLink.task_id == task_id,
            SyncLink.cloud_type != "folder",
            SyncLink.cloud_token != "",
        )
        groups = select(SyncLink.cloud_token, SyncLink.cloud_type).where(*scope).group_by(
            SyncLink.cloud_token, SyncLink.cloud_type,
        ).having(func.count() > 1).subquery()
        stmt = select(SyncLink).join(groups, (
            (groups.c.cloud_token == SyncLink.cloud_token)
            & (groups.c.cloud_type == SyncLink.cloud_type)
        )).where(*scope).order_by(SyncLink.local_path)
        maker = self._session_maker or get_session_maker()
        async with maker() as session:
            return [self._to_item(record) for record in await session.scalars(stmt)]

    async def record_review_attempt(
        self, link: SyncLinkItem, result: str, observed_mtime: float | None
    ) -> None:
        """A retry hint only. Never change the byte baseline, binding, or write authority."""
        if result not in {"review_required", "identity_review", "failed"}:
            raise ValueError("无效的核对进度")
        maker = self._session_maker or get_session_maker()
        if link.account_id != self._account_id():
            raise RuntimeError("核对账号已变化")
        async with maker() as session, session.begin():
            await session.execute(update(SyncLink).where(
                SyncLink.account_id == link.account_id,
                SyncLink.task_id == link.task_id,
                SyncLink.local_path == link.local_path,
                SyncLink.cloud_type == link.cloud_type,
                SyncLink.cloud_token == link.cloud_token,
                SyncLink.updated_at == link.updated_at,
                SyncLink.review_checked_at == link.review_checked_at,
                SyncLink.review_pending.is_(True),
            ).values(review_checked_at=time.time(), review_seen_mtime=observed_mtime, review_result=result))

    async def pending_reviews(self, task_id: str) -> list[SyncLinkItem]:
        maker = self._session_maker or get_session_maker()
        async with maker() as session:
            rows = await session.scalars(select(SyncLink).where(
                SyncLink.account_id == self._account_id(), SyncLink.task_id == task_id,
                SyncLink.review_pending.is_(True),
            ).order_by(SyncLink.local_path))
            return [self._to_item(row) for row in rows]

    async def signatures_for_paths(
        self, task_id: str, paths: set[str],
    ) -> list[tuple[str, int | None, float | None, str | None]]:
        """Use the scoped primary key for small watcher batches."""
        maker = self._session_maker or get_session_maker()
        async with maker() as session:
            rows = await session.execute(select(
                SyncLink.local_path, SyncLink.local_size, SyncLink.local_mtime, SyncLink.local_hash,
                SyncLink.review_pending,
            ).where(
                SyncLink.account_id == self._account_id(), SyncLink.task_id == task_id,
                SyncLink.local_path.in_(paths),
            ))
            return [(path, size, mtime, None if pending else digest)
                    for path, size, mtime, digest, pending in rows]

    async def iter_local_signatures(
        self, task_id: str, *, batch_size: int = 256,
    ) -> AsyncIterator[tuple[str, int | None, float | None, str | None]]:
        """上传预检只使用路径、长度、修改时间和内容摘要，保留原有路径规范化和多账号隔离。"""
        session_maker = self._session_maker or get_session_maker()
        stmt = select(
            SyncLink.local_path, SyncLink.local_size, SyncLink.local_mtime, SyncLink.local_hash,
            SyncLink.review_pending,
        ).where(
            SyncLink.account_id == self._account_id(), SyncLink.task_id == task_id,
        ).execution_options(yield_per=batch_size)
        async with session_maker() as session:
            rows = await session.stream(stmt)
            try:
                async for batch in rows.partitions(batch_size):
                    for path, size, mtime, digest, pending in batch:
                        # Unverified baselines cannot prove equality. The independent
                        # review queue is responsible for reading these documents.
                        yield path, size, mtime, None if pending else digest
            finally:
                await rows.close()

    async def iter_by_task(
        self, task_id: str, *, batch_size: int = 256
    ) -> AsyncIterator[SyncLinkItem]:
        """单次查询分批取数。中途失败向上传播，不能当作完整清单。"""
        session_maker = self._session_maker or get_session_maker()
        stmt = select(SyncLink).where(
            SyncLink.account_id == self._account_id(), SyncLink.task_id == task_id,
        ).order_by(SyncLink.local_path).execution_options(yield_per=batch_size)
        async with session_maker() as session:
            result = await session.stream_scalars(stmt)
            try:
                async for row in result:
                    yield self._to_item(row)
            finally:
                await result.close()

    async def list_by_task(self, task_id: str) -> list[SyncLinkItem]:
        try:
            return [item async for item in self.iter_by_task(task_id)]
        except SQLAlchemyError:
            logger.exception("同步映射查询失败，已忽略: task_id={}", task_id)
            return []

    async def list_all(self) -> list[SyncLinkItem]:
        session_maker = self._session_maker or get_session_maker()
        try:
            async with session_maker() as session:
                stmt = select(SyncLink).where(
                    SyncLink.account_id == self._account_id()
                )
                result = await session.execute(stmt)
                return [self._to_item(row) for row in result.scalars().all()]
        except SQLAlchemyError:
            logger.exception("同步映射查询失败，已忽略")
            return []

    async def delete_by_task(self, task_id: str) -> int:
        """删除指定任务的所有同步映射，返回删除数量。"""
        session_maker = self._session_maker or get_session_maker()
        try:
            async with session_maker() as session:
                stmt = delete(SyncLink).where(
                    SyncLink.account_id == self._account_id(),
                    SyncLink.task_id == task_id,
                )
                result = await session.execute(stmt)
                await session.commit()
                count = result.rowcount or 0  # type: ignore[union-attr]
                logger.info("已清除任务 {} 的 {} 条同步映射", task_id, count)
                return count
        except SQLAlchemyError:
            logger.exception("同步映射删除失败: task_id={}", task_id)
            return 0

    async def delete_by_local_path(self, local_path: str) -> bool:
        session_maker = self._session_maker or get_session_maker()
        try:
            async with session_maker() as session:
                record = await session.get(
                    SyncLink, (self._account_id(), local_path)
                )
                if not record:
                    return False
                await session.delete(record)
                await session.commit()
                return True
        except SQLAlchemyError:
            logger.exception("同步映射删除失败: {}", local_path)
            return False

    @staticmethod
    def _to_item(record: SyncLink) -> SyncLinkItem:
        return SyncLinkItem(
            account_id=record.account_id,
            local_path=record.local_path,
            cloud_token=record.cloud_token,
            cloud_type=record.cloud_type,
            task_id=record.task_id,
            updated_at=record.updated_at,
            cloud_parent_token=record.cloud_parent_token,
            local_hash=record.local_hash,
            local_size=record.local_size,
            local_mtime=record.local_mtime,
            cloud_revision=record.cloud_revision,
            cloud_mtime=record.cloud_mtime,
            local_resource_signature=record.local_resource_signature,
            resource_sync_revision=record.resource_sync_revision,
            placeholder_refresh_revision=record.placeholder_refresh_revision,
            cloud_name=record.cloud_name,
            review_pending=record.review_pending,
            via_shortcut=record.via_shortcut,
            pair_role=record.pair_role,
            pair_path=record.pair_path,
            origin_hash=record.origin_hash,
            review_checked_at=record.review_checked_at,
            review_seen_mtime=record.review_seen_mtime,
            review_result=record.review_result,
        )


__all__ = ["SyncLinkItem", "SyncLinkService"]
