from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

from loguru import logger
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.db.models import SyncLink, SyncBlockState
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
) -> AsyncIterator[tuple[str, int | None, float | None]]:
    if hasattr(service, "iter_local_signatures"):
        async for signature in service.iter_local_signatures(task_id):
            yield signature
    else:
        async for link in stream_task_links(service, task_id):
            yield link.local_path, link.local_size, link.local_mtime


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
    ) -> SyncLinkItem:
        session_maker = self._session_maker or get_session_maker()
        updated_at = updated_at if updated_at is not None else time.time()
        try:
            async with session_maker() as session:
                account_id = self._account_id()
                record = await session.get(SyncLink, (account_id, local_path))
                if record:
                    if record.review_pending and (record.cloud_token != cloud_token or record.cloud_type != cloud_type):
                        raise RuntimeError("历史映射尚未核对，拒绝更换已绑定对象")
                    if cloud_name is not None or record.cloud_token != cloud_token:
                        record.cloud_name = cloud_name
                    if via_shortcut is not None:
                        record.via_shortcut = via_shortcut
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
        )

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

    async def iter_local_signatures(
        self, task_id: str, *, batch_size: int = 256,
    ) -> AsyncIterator[tuple[str, int | None, float | None]]:
        """上传预检只使用这三列，保留原有路径规范化和多账号隔离。"""
        session_maker = self._session_maker or get_session_maker()
        stmt = select(SyncLink.local_path, SyncLink.local_size, SyncLink.local_mtime).where(
            SyncLink.account_id == self._account_id(), SyncLink.task_id == task_id,
        ).execution_options(yield_per=batch_size)
        async with session_maker() as session:
            rows = await session.stream(stmt)
            try:
                async for batch in rows.partitions(batch_size):
                    for path, size, mtime in batch:
                        yield path, size, mtime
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
        )


__all__ = ["SyncLinkItem", "SyncLinkService"]
