from __future__ import annotations

from pathlib import Path

from src.services.conflict_service import ConflictItem, ConflictService
from src.services.sync_link_service import SyncLinkService
from src.services.transfer_guard import fingerprint
from src.services.sync_runner import SyncTaskRunner
from src.services.sync_task_service import SyncTaskService


class ConflictResolutionError(RuntimeError):
    pass


class ConflictResolutionService:
    def __init__(
        self,
        *,
        conflict_service: ConflictService | None = None,
        task_service: SyncTaskService | None = None,
        link_service: SyncLinkService | None = None,
    ) -> None:
        self._conflict_service = conflict_service or ConflictService()
        self._task_service = task_service or SyncTaskService()
        self._link_service = link_service or SyncLinkService()

    async def resolve_conflict(
        self,
        conflict_id: str,
        action: str,
        *,
        runner: SyncTaskRunner | None,
    ) -> ConflictItem | None:
        if runner is None:
            raise ConflictResolutionError("同步执行器不可用")
        conflict = await self._conflict_service.get_conflict(conflict_id)
        if not conflict:
            return None
        if conflict.resolved:
            raise ConflictResolutionError("此冲突已处理")
        path = Path(conflict.local_path)
        link = await self._link_service.get_by_local_path(conflict.local_path)
        if (not link or link.cloud_token != conflict.cloud_token
                or (link.local_hash or "") != conflict.db_hash):
            raise ConflictResolutionError("同步关系或基线已改变，请重新检查冲突")
        task = await self._task_service.get_task(link.task_id)
        if not task or not path.resolve().is_relative_to(Path(task.local_path).resolve()):
            raise ConflictResolutionError("未找到关联同步任务")
        try:
            if not conflict.local_hash or fingerprint(path) != conflict.local_hash:
                raise ConflictResolutionError("本地内容已再次修改，请重新检查冲突")
            if action == "use_local":
                result = await runner.run_conflict_upload(task, path)
            elif action == "use_cloud":
                result = await runner.run_conflict_download(task, path, conflict.cloud_token)
            else:
                raise ConflictResolutionError(f"不支持的冲突解决动作: {action}")
            if result.state != "success" or result.failed_files or result.completed_files != 1:
                raise ConflictResolutionError("操作未确认完成，保留冲突记录")
        except ConflictResolutionError:
            raise
        except Exception as exc:
            raise ConflictResolutionError(str(exc)) from exc
        return await self._conflict_service.resolve(conflict_id, action)

__all__ = ["ConflictResolutionError", "ConflictResolutionService"]
