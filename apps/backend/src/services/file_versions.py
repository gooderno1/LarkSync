"""Drive file versions. All mutations require a fresh confirmation of both byte streams."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import itertools
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.services.account_runtime import current_open_base_url
from src.services.drive_service import DriveService
from src.services.feishu_client import FeishuClient
from src.services.file_downloader import FileDownloader
from src.services.file_uploader import FileUploader
from src.services.file_workspace import (
    BoundFile,
    FileWorkspace,
    WorkspaceError,
    checked_path,
)
from src.services.markdown_identity import direction_allowed
from src.services.sync_scope import exceeds_upload_limit
from src.services.transfer_guard import (
    fingerprint,
    history_dir,
    install_download,
    keep_version,
    signature,
    stage_download,
)

NUMBER = re.compile(r"[0-9]{1,19}")
DIGEST = re.compile(r"[0-9a-f]{64}")


class VersionChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["remote", "local"]
    version: str

    @model_validator(mode="after")
    def valid_version(self):
        if not (NUMBER if self.source == "remote" else DIGEST).fullmatch(self.version):
            raise ValueError("无效的版本")
        return self


class VersionRow(VersionChoice):
    size: int | None = Field(default=None, ge=0)
    edited_at: float | None = None
    deleted: bool = False
    action: str = ""


class VersionPage(BaseModel):
    remote: list[VersionRow] = Field(default_factory=list)
    next_cursor: str | None = None
    local: list[VersionRow] = Field(default_factory=list)
    warning: str | None = None
    can_restore: bool = False


class Comparison(BaseModel):
    current_hash: str | None
    current_size: int | None
    selected_hash: str
    selected_size: int
    diff: str | None = None
    truncated: bool = False


def compare_files(current: Path, selected: Path) -> Comparison:
    before = signature(current) if current.is_file() else None
    after = signature(selected)
    result = Comparison(
        current_hash=before[0] if before else None,
        current_size=before[1] if before else None,
        selected_hash=after[0],
        selected_size=after[1],
    )
    if not before or before[0] == after[0] or max(before[1], after[1]) > 256 * 1024:
        return result
    try:

        def lines(path: Path, digest: str) -> list[str]:
            with path.open("rb") as handle:
                data = handle.read(256 * 1024 + 1)
            if hashlib.sha256(data).hexdigest() != digest:
                raise WorkspaceError("比较时内容已改变，请重试")
            if b"\0" in data:
                return []
            return data.decode("utf-8").splitlines(keepends=True)

        old, new = lines(selected, after[0]), lines(current, before[0])
    except UnicodeError:
        return result
    if old and new and max(len(old), len(new)) <= 2000:
        changes = list(
            itertools.islice(difflib.unified_diff(old, new, "所选版本", "当前本地", n=2, lineterm=""), 101)
        )
        text = "\n".join(line.rstrip("\r\n") for line in changes[:100])
        result.truncated = len(changes) > 100 or len(text) > 16000
        result.diff = text[:16000]
    return result


async def remote_history(
    client: FeishuClient, base: str, file_token: str, cursor: str | None = None,
) -> VersionPage:
    params = {"only_tag": True, "page_size": 20}
    if cursor:
        if not NUMBER.fullmatch(cursor):
            raise WorkspaceError("历史分页参数无效")
        params["last_edit_time"] = cursor
    url = f"{base}/open-apis/drive/v1/files/{file_token}/history"
    response = await client.request_with_retry("GET", url, params=params)
    if response.status_code != 200:
        raise WorkspaceError("飞书版本列表暂不可用")
    payload = response.json()
    data = payload.get("data")
    if payload.get("code") != 0 or not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise WorkspaceError("未取得有效的飞书版本列表")
    page = VersionPage()
    last = ""
    for item in data["items"]:
        last = str(item.get("edit_time", ""))
        edited = float(last) if NUMBER.fullmatch(last) else None
        while edited and edited >= 10**11:
            edited /= 1000
        if not item.get("version"):
            continue
        page.remote.append(
            VersionRow(
                source="remote",
                version=str(item["version"]),
                size=item.get("size"),
                edited_at=edited,
                deleted=item.get("is_deleted", False),
                action={1: "上传", 2: "改名", 3: "已删除", 4: "恢复"}.get(item.get("type"), "版本"),
            )
        )
    if data.get("has_more"):
        if not NUMBER.fullmatch(last) or last == cursor:
            raise WorkspaceError("飞书历史分页不完整，已停止操作")
        page.next_cursor = last
    return page


class FileVersions:
    def __init__(self, workspace: FileWorkspace, client: FeishuClient):
        self.ws = workspace
        self.client = client
        self.base = current_open_base_url().rstrip("/")
        self.downloader = FileDownloader(client=client)

    async def page(self, bound: BoundFile, cursor: str | None = None) -> VersionPage:
        if bound.link.cloud_type != "file":
            raise WorkspaceError("在线文档只支持查看本地保护副本")
        return await remote_history(self.client, self.base, bound.link.cloud_token, cursor)

    def can_restore(self, bound: BoundFile) -> bool:
        return bool(
            bound.link.cloud_type == "file"
            and bound.link.local_hash
            and bound.path.is_file()
            and direction_allowed(self.ws.task, bound.link, "download")
            and direction_allowed(self.ws.task, bound.link, "upload")
        )

    async def listing(self, bound: BoundFile, cursor: str | None = None) -> VersionPage:
        result = VersionPage()
        if bound.link.cloud_type == "file":
            try:
                result = await self.page(bound, cursor)
                result.can_restore = self.can_restore(bound) and bool(result.remote)
            except Exception:
                result.warning = "飞书历史暂不可用，请检查网络、账号权限及租户版本能力。仍可另存本机副本。"
        else:
            result.warning = (
                "此文件对应飞书在线文档。这里只能另存受保护的本地版本，云端修订记录请在飞书查看。"
            )
        root = history_dir(self.ws.task.id, bound.path)
        if root.is_dir() and not root.is_symlink():
            for path in root.iterdir():
                if DIGEST.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                    info = path.stat()
                    result.local.append(
                        VersionRow(
                            source="local",
                            version=path.name,
                            edited_at=info.st_mtime,
                            size=info.st_size,
                            action="本机保护",
                        )
                    )
            result.local.sort(key=lambda row: row.edited_at or 0, reverse=True)
        return result

    async def find_version(self, bound: BoundFile, version: str) -> VersionRow:
        cursor = None
        seen = set()
        while cursor not in seen:
            seen.add(cursor)
            page = await self.page(bound, cursor)
            for row in page.remote:
                if row.version == version:
                    if row.deleted or row.action == "已删除":
                        raise WorkspaceError("所选版本已删除")
                    return row
            cursor = page.next_cursor
            if not cursor:
                break
        raise WorkspaceError("未能确认所选历史版本")

    @asynccontextmanager
    async def snapshot(self, bound: BoundFile, choice: VersionChoice) -> AsyncIterator[Path]:
        with tempfile.TemporaryDirectory(prefix="larksync-version-") as name:
            folder = Path(name)
            if choice.source == "local":
                root = history_dir(self.ws.task.id, bound.path)
                source = checked_path(root, choice.version)
                if not source.is_file():
                    raise WorkspaceError("该本地版本已不可用")
                path = folder / bound.path.name
                await asyncio.to_thread(shutil.copyfile, source, path)
                if await asyncio.to_thread(fingerprint, path) != choice.version:
                    raise WorkspaceError("本地历史副本校验失败")
            else:
                row = await self.find_version(bound, choice.version)
                path = await self.downloader.download_version(
                    bound.link.cloud_token, choice.version, folder, bound.path.name
                )
                if row.size is not None and row.size != path.stat().st_size:
                    raise WorkspaceError("飞书返回的版本大小不匹配")
            yield path

    async def compare(self, bound: BoundFile, choice: VersionChoice) -> Comparison:
        async with self.snapshot(bound, choice) as selected:
            await self.ws.resolve(bound.relative, bound.binding)
            return await asyncio.to_thread(compare_files, bound.path, selected)

    async def save_copy(self, bound: BoundFile, choice: VersionChoice, expected: str) -> Path:
        async with self.snapshot(bound, choice) as selected:
            await self.ws.resolve(bound.relative, bound.binding)
            if await asyncio.to_thread(fingerprint, selected) != expected:
                raise WorkspaceError("历史内容与预览不符")
            target = self.ws.recovery_folder(bound) / bound.path.name

            def save():
                with target.open("xb") as out, selected.open("rb") as source:
                    shutil.copyfileobj(source, out, 1024 * 1024)
                    out.flush()
                    os.fsync(out.fileno())
                if fingerprint(target) != expected:
                    raise WorkspaceError("另存副本校验失败")

            await asyncio.to_thread(save)
            return target

    async def restore(self, bound: BoundFile, choice: VersionChoice, current: str, expected: str) -> str:
        bound = await self.ws.resolve(bound.relative, bound.binding)
        if not self.can_restore(bound) or current == expected or bound.link.local_hash != current:
            raise WorkspaceError("仅可恢复未改动的双向普通文件，请先核对当前版本")
        async with self.snapshot(bound, choice) as selected:
            digest, size, _ = await asyncio.to_thread(signature, selected)
            if digest != expected or not size:
                raise WorkspaceError("版本为空或内容与预览不符，请先另存核对")
            if exceeds_upload_limit(self.ws.task, bound.path, size=size):
                raise WorkspaceError("所选版本超过上传上限，请另存副本或核对大小例外")
            parent = await self.ws.confirm_member(DriveService(client=self.client), bound)
            task_id = self.ws.task.id
            self.ws.protected_storage(bound)
            await asyncio.to_thread(keep_version, task_id, bound.path, bound.path, current)
            head = await self.page(bound)
            if not head.remote:
                raise WorkspaceError("无法确认云端最新版本")
            token = bound.link.cloud_token
            if not await self.downloader.matches_file(
                token, expected_hash=current, expected_size=bound.link.local_size
            ):
                raise WorkspaceError("云端已变化，未恢复")
            fresh = await self.ws.resolve(bound.relative, bound.binding)
            if (
                fresh.link.local_hash != current
                or await asyncio.to_thread(fingerprint, bound.path) != current
            ):
                raise WorkspaceError("本地已变化，未恢复")

            async def recheck() -> None:
                check = await self.ws.resolve(bound.relative, bound.binding)
                if (
                    check.link.local_hash != current
                    or await asyncio.to_thread(fingerprint, bound.path) != current
                ):
                    raise WorkspaceError("恢复前本地已变化")
                latest = await self.page(bound)
                if not latest.remote or latest.remote[0] != head.remote[0]:
                    raise WorkspaceError("恢复前飞书版本已变化")
                await self.ws.confirm_member(DriveService(client=self.client), bound)

            receipt = None
            if choice.source == "remote":
                await recheck()
            try:
                if choice.source == "remote":
                    response = await self.client.request_with_retry(
                        "POST",
                        f"{self.base}/open-apis/drive/v1/files/{token}/revert",
                        json={"version": choice.version},
                        before_retry=recheck,
                    )
                    if response.status_code != 200 or response.json().get("code") != 0:
                        raise WorkspaceError("无法确认飞书恢复结果")
                else:
                    receipt = await FileUploader(client=self.client, before_commit=recheck).publish_snapshot(
                        selected,
                        parent,
                        existing_token=token,
                        expected_hash=current,
                        expected_size=bound.link.local_size,
                        **({"remote_name": bound.link.cloud_name} if bound.link.cloud_name else {}),
                    )
                updated = await self.page(bound)
                if not updated.remote:
                    raise WorkspaceError("未确认新版本")
                new = updated.remote[0]
                if (
                    new.deleted
                    or new.version in {v.version for v in head.remote}
                    or new.version == choice.version
                    or not new.edited_at
                    or not head.remote[0].edited_at
                    or new.edited_at < head.remote[0].edited_at
                    or (choice.source == "remote" and new.action != "恢复")
                    or (
                        choice.source == "local"
                        and (new.action != "上传" or receipt is None or new.version != receipt.version)
                    )
                ):
                    raise WorkspaceError("未确认新版本")
                version = new.version
                if not await self.downloader.matches_file(token, expected_hash=digest, expected_size=size):
                    raise WorkspaceError("云端恢复后回读不一致")
                final = await self.page(bound)
                if not final.remote or final.remote[0] != new:
                    raise WorkspaceError("恢复后版本再次变化")
                await self.ws.confirm_member(DriveService(client=self.client), bound)
                await self.ws.resolve(bound.relative, bound.binding)

                def install():
                    with stage_download(bound.path) as stage:
                        shutil.copyfile(selected, stage)
                        if fingerprint(stage) != expected:
                            raise WorkspaceError("恢复副本已改变")
                        return install_download(task_id, bound.path, stage, current, baseline=current)

                digest, size, mtime = await asyncio.to_thread(install)
                await self.ws.links.upsert_link(
                    local_path=str(bound.path),
                    cloud_token=token,
                    cloud_type="file",
                    task_id=task_id,
                    cloud_parent_token=parent,
                    cloud_revision=version,
                    cloud_mtime=new.edited_at,
                    local_hash=digest,
                    local_size=size,
                    local_mtime=mtime,
                )
                return version
            except Exception as exc:
                raise WorkspaceError(
                    "恢复未能完整确认。云端可能已更新，本地旧版已保存，请刷新并核对两端后再操作。"
                ) from exc
