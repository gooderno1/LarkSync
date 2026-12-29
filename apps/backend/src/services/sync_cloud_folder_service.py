from __future__ import annotations

from src.services.sync_runtime import runtime_wait

import asyncio
import time
from pathlib import Path
from typing import Callable

from loguru import logger

from src.services.drive_service import DriveFile, DriveService
from src.services.path_sanitizer import sanitize_path_segment
from src.services.sync_link_service import SyncLinkService
from src.services.sync_task_service import SyncTaskItem

ShouldIgnorePath = Callable[[SyncTaskItem, Path], bool]
SupportsMdCloudMirror = Callable[[DriveService], bool]
CloudAlreadyDeletedPredicate = Callable[[Exception], bool]


class SyncCloudFolderService:
    def __init__(
        self,
        *,
        link_service: SyncLinkService,
        should_ignore_path: ShouldIgnorePath,
        md_mirror_folder_name: str,
    ) -> None:
        self._link_service = link_service
        self._should_ignore_path = should_ignore_path
        self._md_mirror_folder_name = md_mirror_folder_name
        self._cache: dict[tuple[str, str], str] = {}

    @property
    def cache(self) -> dict[tuple[str, str], str]:
        return self._cache

    def replace_cache(self, cache: dict[tuple[str, str], str]) -> None:
        self._cache = dict(cache)

    async def _mirror_folder(
        self, task: SyncTaskItem, drive_service: DriveService, *, path: Path | None = None, create: bool,
    ) -> str | None:
        # Check the path before even creating the mirror root. Folder names (including
        # "root") never identify cached locations from a previous upload or task.
        parts = ()
        if path is not None:
            try:
                relative = path.relative_to(Path(task.local_path))
            except ValueError as exc:
                raise RuntimeError("镜像不属于当前任务，未上传") from exc
            if not relative.name or ".." in relative.parts:
                raise RuntimeError("镜像路径无效，未上传")
            parts = relative.parent.parts
        parent = task.cloud_folder_token
        seen = {parent}
        for name in (self._md_mirror_folder_name, *parts):
            token = await self.find_subfolder(drive_service, parent, name)
            if not token:
                if not create:
                    return None
                token = await drive_service.create_folder(parent, name)
            if not token or token in seen:
                raise RuntimeError("无法核对镜像目录层级，未上传")
            seen.add(token)
            parent = token
        return parent

    async def find_md_mirror_parent_no_create(
        self, *, task: SyncTaskItem, path: Path, drive_service: DriveService,
    ) -> str | None:
        return await self._mirror_folder(task, drive_service, path=path, create=False)

    async def find_md_mirror_root_no_create(
        self, task: SyncTaskItem, drive_service: DriveService,
    ) -> str | None:
        return await self._mirror_folder(task, drive_service, create=False)

    async def resolve_md_mirror_parent(
        self, *, task: SyncTaskItem, path: Path, drive_service: DriveService,
    ) -> str:
        token = await self._mirror_folder(task, drive_service, path=path, create=True)
        if not token:
            raise RuntimeError("未取得镜像目录")
        return token

    async def ensure_md_mirror_root(
        self, task: SyncTaskItem, drive_service: DriveService,
    ) -> str:
        token = await self._mirror_folder(task, drive_service, create=True)
        if not token:
            raise RuntimeError("未取得镜像根目录")
        return token

    async def resolve_cloud_parent(
        self,
        task: SyncTaskItem,
        path: Path,
        drive_service: DriveService,
    ) -> str:
        try:
            relative = path.relative_to(Path(task.local_path))
        except ValueError as exc:
            raise RuntimeError("上传目标不属于当前任务") from exc
        if ".." in relative.parts:
            raise RuntimeError("上传路径包含越级目录")

        parent_parts = relative.parent.parts
        if not parent_parts or parent_parts == (".",):
            return task.cloud_folder_token

        current_token = task.cloud_folder_token
        accumulated = ""
        for part in parent_parts:
            accumulated = f"{accumulated}/{part}" if accumulated else part
            cache_key = (task.id, accumulated)
            parent_token = current_token
            # A past location cannot prove current membership or authorize a recreation.
            previous = await self._link_service.get_by_local_path(str(Path(task.local_path) / accumulated))
            existing_token = await self.find_subfolder(drive_service, current_token, part)
            if previous and (
                previous.account_id != task.account_id or previous.task_id != task.id
                or previous.cloud_type != "folder" or previous.via_shortcut
                or previous.cloud_token != existing_token
                or (previous.cloud_parent_token and previous.cloud_parent_token != parent_token)
            ):
                raise RuntimeError("上级目录与已确认映射不符，未创建或重新绑定")
            if existing_token:
                self._cache[cache_key] = existing_token
                current_token = existing_token
                if previous:
                    continue
                await self.link_local_folder(
                    task=task,
                    relative_folder=Path(accumulated),
                    cloud_token=existing_token,
                    cloud_parent_token=parent_token,
                )
                continue

            new_token = await drive_service.create_folder(current_token, part)
            self._cache[cache_key] = new_token
            current_token = new_token
            await self.link_local_folder(
                task=task,
                relative_folder=Path(accumulated),
                cloud_token=new_token,
                cloud_parent_token=parent_token,
            )
            logger.info(
                "创建云端子文件夹: task_id={} path={} token={}",
                task.id,
                accumulated,
                new_token,
            )

        return current_token

    async def link_local_folder(
        self,
        *,
        task: SyncTaskItem,
        relative_folder: Path,
        cloud_token: str,
        cloud_parent_token: str | None,
    ) -> None:
        local_path = Path(task.local_path) / relative_folder
        if self._should_ignore_path(task, local_path):
            return
        await self._link_service.upsert_link(
            local_path=str(local_path),
            cloud_token=cloud_token,
            cloud_type="folder",
            task_id=task.id,
            updated_at=time.time(),
            cloud_parent_token=cloud_parent_token,
        )

    async def find_subfolder(
        self,
        drive_service: DriveService,
        parent_token: str,
        name: str,
    ) -> str | None:
        expected_name = (name or "").strip().casefold()
        entries = await self.list_files_all(drive_service, parent_token)
        matches = [
            item for item in entries if item.type in {"folder", "shortcut"}
            and sanitize_path_segment(item.name).strip().casefold() == expected_name
        ]
        if len(matches) > 1:
            raise RuntimeError("存在多个同名子目录，无法确定上传目标")
        if not matches:
            return None
        found = matches[0]
        if (
            not found.token or found.token == parent_token or found.type != "folder" or found.shortcut_info
            or (found.parent_token and found.parent_token != parent_token)
            or sum(item.token == found.token for item in entries) != 1
        ):
            raise RuntimeError("子目录身份有歧义，不能通过快捷方式或重复入口上传")
        return found.token

    async def list_folder_tokens(
        self, drive_service: DriveService, folder_token: str
    ) -> set[str]:
        items = await self.list_files_all(drive_service, folder_token)
        return {item.token for item in items}

    async def list_files_all(
        self, drive_service: DriveService, folder_token: str
    ) -> list[DriveFile]:
        files: list[DriveFile] = []
        page_token: str | None = None
        seen: set[str] = set()
        while True:
            result = await drive_service.list_files(folder_token, page_token=page_token)
            files.extend(result.files)
            if not result.has_more:
                break
            if not result.next_page_token or result.next_page_token in seen:
                raise RuntimeError("目录分页游标缺失或重复，不能确认文件清单")
            page_token = result.next_page_token
            seen.add(page_token)
        return files

    async def find_existing_doc_by_name(
        self,
        *,
        drive_service: DriveService,
        folder_token: str,
        expected_name: str,
        parse_mtime: Callable[[str | int | float | None], float],
    ) -> str | None:
        items = await self.list_files_all(drive_service, folder_token)
        matched = [
            item for item in items if item.type in {"docx", "doc"} and item.name == expected_name
        ]
        if not matched:
            return None
        matched.sort(key=lambda item: parse_mtime(item.modified_time), reverse=True)
        return matched[0].token

    async def wait_for_imported_doc(
        self,
        *,
        drive_service: DriveService,
        folder_token: str,
        expected_name: str,
        existing_tokens: set[str],
        poll_attempts: int,
        poll_interval: float,
    ) -> DriveFile | None:
        with runtime_wait("remote_import"):
            for attempt in range(poll_attempts):
                items = await self.list_files_all(drive_service, folder_token)
                for item in items:
                    if (
                        item.name == expected_name
                        and item.type in {"docx", "doc"}
                        and item.token not in existing_tokens
                    ):
                        return item
                if attempt < poll_attempts - 1:
                    with runtime_wait("remote_import", delay=poll_interval, attempt=attempt + 1):
                        await asyncio.sleep(poll_interval)
            return None


__all__ = ["SyncCloudFolderService"]
