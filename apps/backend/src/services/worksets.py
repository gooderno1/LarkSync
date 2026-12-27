"""On-demand integrity checks and offline, task-owned recovery."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from src.services.docx_revision import parse_revision
from src.services.docx_service import DocxService
from src.services.drive_service import DriveService
from src.services.file_downloader import FileDownloader
from src.services.file_workspace import BoundFile, FileWorkspace, WorkspaceError
from src.services.markdown_identity import direction_allowed
from src.services.reference_graph import Member, WorksetReport, inspect_graph
from src.services.sync_link_service import stream_task_links
from src.services.workset_archive import Mode, PinEntry, PinStore, Recovery


@dataclass
class CloudProof:
    drive: DriveService
    files: FileDownloader
    docs: DocxService

    async def check(self, ws: FileWorkspace, item: Member):
        # Never fetch a URL from the document. Only scoped, live Drive identities.
        item.cloud = "unavailable"
        if not item.binding or item.baseline in {"pending", "protected"}:
            return
        try:
            bound = await ws.resolve(item.path, item.binding)
            if bound.link.via_shortcut or not direction_allowed(ws.task, bound.link, "download"):
                return
            await ws.member(self.drive, bound)
            link = bound.link
            if link.cloud_type == "file":
                same = await self.files.matches_file(
                    link.cloud_token, expected_hash=item.sha256, expected_size=item.size
                )
                await ws.member(self.drive, bound)
                item.cloud = "same" if same else "different"
            elif link.cloud_type in {"doc", "docx"}:
                revision = await self.docs.read_revision(link.cloud_token)
                await ws.member(self.drive, bound)
                expected = parse_revision(link.cloud_revision)
                if not expected or not revision:
                    return
                if revision == expected:
                    item.cloud = "revision"
                    item.version = str(revision)
                elif revision:
                    item.cloud = "different"
        except Exception:
            # No cloud exception text, credentials or identifiers in the report.
            item.cloud = "unavailable"


class Worksets:
    def __init__(self, workspace: FileWorkspace):
        self.ws = workspace
        self.store = PinStore(workspace)

    def storage(self):
        return self.store.storage()

    async def inspect(self, bound: BoundFile) -> WorksetReport:
        bound = await self.ws.resolve(bound.relative, bound.binding)
        links = [item async for item in stream_task_links(self.ws.links, self.ws.task.id)]
        try:
            return await asyncio.to_thread(inspect_graph, self.ws, bound, links)
        except (ValueError, OSError) as exc:
            raise WorkspaceError("无法读取部分引用，请检查路径、权限或文件变化") from exc

    async def verify(self, bound: BoundFile, proof: str, remote: CloudProof) -> WorksetReport:
        report = await self.inspect(bound)
        if proof != report.proof:
            raise WorkspaceError("执行云端检查前文件已变化，请重新核对")
        for member in report.members:
            await remote.check(self.ws, member)
        if proof != (await self.inspect(bound)).proof:
            raise WorkspaceError("核对期间本机内容变化，请重新检查")
        return report

    async def pin(self, bound: BoundFile, proof: str, *, mode: Mode = "workset") -> PinEntry:
        report = await self.inspect(bound)
        if proof != report.proof:
            raise WorkspaceError("工作集在预览后有变化，请重新检查")
        manifest = self.store.prepare(report, mode)
        try:
            return await asyncio.to_thread(self.store.publish, manifest)
        except OSError as exc:
            raise WorkspaceError("固定失败，请检查文件和历史目录的空间及访问权限") from exc

    async def listing(self) -> list[PinEntry]:
        return await asyncio.to_thread(self.store.listing)

    async def restore(self, identifier: str) -> Recovery:
        try:
            return await asyncio.to_thread(self.store.restore, identifier)
        except (OSError, OverflowError, ValueError) as exc:
            raise WorkspaceError("无法校验归档或写入恢复区，未确认恢复") from exc
