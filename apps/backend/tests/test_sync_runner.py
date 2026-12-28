import asyncio
import os
import time
from pathlib import Path

import hashlib

import pytest

from src.core.config import ConfigManager
from src.services.drive_service import DriveFile, DriveFileList, DriveNode
from src.services.file_writer import FileWriter
from src.services.export_task_service import (
    ExportTaskCreateResult,
    ExportTaskError,
    ExportTaskResult,
)
from src.services.sync_link_service import SyncLinkItem
from src.services.sync_runner import (
    SyncTaskRunner,
    SyncTaskStatus,
    _merge_synced_link_map,
    _parse_mtime,
)
from src.services.sync_event_store import SyncEventStore
from src.services.sync_runner_state import SyncFileEvent
from src.services.sync_task_service import SyncTaskItem
from src.services.watcher import FileChangeEvent


class FakeDriveService:
    def __init__(self, tree: DriveNode) -> None:
        self._tree = tree
        self.calls: list[tuple[str, str | None]] = []

    async def scan_folder(self, folder_token: str, name: str | None = None, *, skip_folder=None, on_file=None) -> DriveNode:
        self.calls.append((folder_token, name))
        return self._tree

    async def close(self) -> None:
        return None


class FakeDocxService:
    async def list_blocks(self, document_id: str, user_id_type: str = "open_id"):
        return []

    async def close(self) -> None:
        return None


class FakeTranscoder:
    async def to_markdown(
        self,
        document_id: str,
        blocks: list[dict],
        *,
        base_dir=None,
        link_map=None,
    ) -> str:
        return f"# {document_id}"

    async def close(self) -> None:
        return None


class FakeFileDownloader:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.export_calls: list[tuple[str, str]] = []

    async def download(self, file_token: str, file_name: str, target_dir: Path, mtime: float):
        self.calls.append((file_token, file_name))
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / file_name
        path.write_bytes(b"data")

    async def download_exported_file(
        self, file_token: str, file_name: str, target_dir: Path, mtime: float
    ):
        self.export_calls.append((file_token, file_name))
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / file_name
        path.write_bytes(b"exported")

    async def close(self) -> None:
        return None


class FakeFileUploader:
    async def close(self) -> None:
        return None


class FakeImportTaskService:
    async def close(self) -> None:
        return None


class FakeTombstoneService:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.pending: list[dict] = []
        self.marked: list[tuple[str, str, str | None, float | None]] = []

    async def create_or_refresh(self, **kwargs):
        self.created.append(kwargs)
        item = {
            "id": f"tb-{len(self.created)}",
            "task_id": kwargs["task_id"],
            "local_path": kwargs["local_path"],
            "cloud_token": kwargs.get("cloud_token"),
            "cloud_type": kwargs.get("cloud_type"),
            "source": kwargs["source"],
            "status": "pending",
            "reason": kwargs.get("reason"),
            "detected_at": time.time(),
            "expire_at": kwargs["expire_at"],
            "executed_at": None,
        }
        self.pending.append(item)
        return item

    async def list_pending(self, task_id: str, *, before: float | None = None):
        entries = [
            item
            for item in self.pending
            if item["task_id"] == task_id and item.get("status") in {"pending", "failed"}
        ]
        if before is not None:
            entries = [item for item in entries if item["expire_at"] <= before]
        result = []
        for item in entries:
            result.append(
                type(
                    "Pending",
                    (),
                    item,
                )()
            )
        return result

    async def mark_status(
        self,
        tombstone_id: str,
        *,
        status: str,
        reason: str | None = None,
        expire_at: float | None = None,
    ):
        self.marked.append((tombstone_id, status, reason, expire_at))
        updated: list[dict] = []
        for item in self.pending:
            if item["id"] != tombstone_id:
                updated.append(item)
                continue
            item["status"] = status
            if reason is not None:
                item["reason"] = reason
            if expire_at is not None:
                item["expire_at"] = expire_at
            if status in {"executed", "cancelled"}:
                continue
            updated.append(item)
        self.pending = updated
        return True


class FakeExportTaskService:
    def __init__(self) -> None:
        self.create_calls: list[tuple[str, str, str, str | None]] = []
        self.query_calls: list[tuple[str, str | None]] = []

    async def create_export_task(
        self,
        *,
        file_extension: str,
        file_token: str,
        file_type: str,
        sub_id: str | None = None,
    ):
        self.create_calls.append((file_extension, file_token, file_type, sub_id))
        return ExportTaskCreateResult(ticket="ticket-1")

    async def get_export_task_result(self, ticket: str, *, file_token: str | None = None):
        self.query_calls.append((ticket, file_token))
        return ExportTaskResult(
            file_extension="xlsx",
            type="sheet",
            file_name="表格.xlsx",
            file_token="export-file",
            file_size=10,
            job_status=0,
            job_error_msg=None,
        )

    async def close(self) -> None:
        return None


class FakeSheetService:
    def __init__(self, sheet_ids: list[str] | None = None) -> None:
        self.sheet_ids = sheet_ids or []
        self.calls: list[str] = []

    async def list_sheet_ids(self, spreadsheet_token: str) -> list[str]:
        self.calls.append(spreadsheet_token)
        return list(self.sheet_ids)

    async def close(self) -> None:
        return None


class FakeLinkService:
    def __init__(self, persisted: list[SyncLinkItem] | None = None) -> None:
        self.calls: list[tuple[str, str, str, str, str | None]] = []
        self.items: list[SyncLinkItem] = []
        self._persisted = persisted or []

    async def upsert_link(
        self,
        local_path: str,
        cloud_token: str,
        cloud_type: str,
        task_id: str,
        updated_at=None,
        cloud_parent_token: str | None = None,
        **kwargs,
    ):
        self.calls.append((local_path, cloud_token, cloud_type, task_id, cloud_parent_token))
        item = SyncLinkItem(
            local_path=local_path,
            cloud_token=cloud_token,
            cloud_type=cloud_type,
            task_id=task_id,
            updated_at=0.0 if updated_at is None else float(updated_at),
            cloud_parent_token=cloud_parent_token,
            local_hash=kwargs.get("local_hash"),
            local_size=kwargs.get("local_size"),
            local_mtime=kwargs.get("local_mtime"),
            cloud_revision=kwargs.get("cloud_revision"),
            cloud_mtime=kwargs.get("cloud_mtime"),
            local_resource_signature=kwargs.get("local_resource_signature"),
            resource_sync_revision=kwargs.get("resource_sync_revision"),
            placeholder_refresh_revision=kwargs.get("placeholder_refresh_revision"),
        )
        self.items.append(item)
        self._persisted = [link for link in self._persisted if link.local_path != local_path]
        self._persisted.append(item)
        return item

    async def get_by_local_path(self, local_path: str):
        for item in self._persisted:
            if item.local_path == local_path:
                return item
        return None

    async def list_all(self):
        return list(self._persisted)

    async def list_by_task(self, task_id: str):
        return [item for item in self._persisted if item.task_id == task_id]

    async def delete_by_local_path(self, local_path: str):
        before = len(self._persisted)
        self._persisted = [item for item in self._persisted if item.local_path != local_path]
        return before != len(self._persisted)


class FakeWatcher:
    def __init__(self) -> None:
        self.silenced: list[tuple[str, float | None]] = []

    def silence(self, path: Path, ttl_seconds: float | None = None) -> None:
        self.silenced.append((str(path), ttl_seconds))


class ResourceTranscoder(FakeTranscoder):
    async def to_markdown(
        self,
        document_id: str,
        blocks: list[dict],
        *,
        base_dir=None,
        link_map=None,
    ) -> str:
        base = Path(base_dir)
        assets_dir = base / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        (assets_dir / "logo.png").write_bytes(b"image")
        attachments_dir = base / "attachments"
        attachments_dir.mkdir(parents=True, exist_ok=True)
        (attachments_dir / "brief.pdf").write_bytes(b"pdf")
        return "# doc\n\n![](assets/logo.png)\n\n[brief](attachments/brief.pdf)\n"


class GuardedFileWriter:
    def __init__(self, watcher: FakeWatcher) -> None:
        self._watcher = watcher

    def write_markdown(self, path: Path, content: str, mtime: float) -> None:
        assert str(path) in {item[0] for item in self._watcher.silenced}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        os.utime(path, (mtime, mtime))


class GuardedFileDownloader(FakeFileDownloader):
    def __init__(self, watcher: FakeWatcher) -> None:
        super().__init__()
        self._watcher = watcher

    async def download(self, file_token: str, file_name: str, target_dir: Path, mtime: float):
        path = target_dir / file_name
        assert str(path) in {item[0] for item in self._watcher.silenced}
        await super().download(file_token, file_name, target_dir, mtime)

    async def download_exported_file(
        self, file_token: str, file_name: str, target_dir: Path, mtime: float
    ):
        path = target_dir / file_name
        assert str(path) in {item[0] for item in self._watcher.silenced}
        await super().download_exported_file(file_token, file_name, target_dir, mtime)


class FakeRunStampService:
    def __init__(self) -> None:
        self.marked: list[tuple[str, float | None]] = []

    async def mark_task_run(self, task_id: str, run_at: float | None = None) -> bool:
        self.marked.append((task_id, run_at))
        return True


class GuardProbeRunner(SyncTaskRunner):
    def __init__(self, task_service) -> None:
        super().__init__(task_service=task_service)
        self.calls: list[tuple] = []
        self.downloaded_path: Path | None = None

    async def _run_download(self, task, status, *, allow_deletes: bool = True) -> None:
        self.calls.append(("download", allow_deletes))
        if not allow_deletes and self.downloaded_path is not None:
            self.downloaded_path.write_text("cloud content", encoding="utf-8")

    async def _run_upload(self, task, status, *, allow_deletes: bool = True) -> None:
        self.calls.append(("upload", allow_deletes))

    async def _run_upload_paths(
        self,
        task,
        status,
        paths,
        *,
        allow_deletes: bool = True,
        force_paths=None,
    ) -> None:
        self.calls.append(
            (
                "upload_paths",
                allow_deletes,
                tuple(sorted(Path(path).name for path in paths)),
            )
        )


@pytest.mark.asyncio
async def test_run_task_performs_additive_reconcile_for_new_task(tmp_path: Path) -> None:
    task_service = FakeRunStampService()
    runner = GuardProbeRunner(task_service=task_service)
    preexisting = tmp_path / "local-only.md"
    preexisting.write_text("local content", encoding="utf-8")
    runner.downloaded_path = tmp_path / "downloaded-during-reconcile.md"
    task = SyncTaskItem(
        id="task-new",
        name="新任务",
        local_path=str(tmp_path),
        cloud_folder_token="fld",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
        last_run_at=None,
    )

    await runner.run_task(task)

    assert runner.calls == [
        ("download", False),
        ("upload_paths", False, ("local-only.md",)),
        ("download", True),
        ("upload", True),
    ]
    assert task_service.marked and task_service.marked[0][0] == "task-new"


@pytest.mark.asyncio
async def test_run_task_skips_additive_reconcile_when_recently_run() -> None:
    task_service = FakeRunStampService()
    runner = GuardProbeRunner(task_service=task_service)
    task = SyncTaskItem(
        id="task-recent",
        name="近期任务",
        local_path="C:/docs",
        cloud_folder_token="fld",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
        last_run_at=time.time(),
    )

    await runner.run_task(task)

    assert runner.calls == [("download", True), ("upload", True)]
    assert task_service.marked and task_service.marked[0][0] == "task-recent"


@pytest.mark.asyncio
async def test_download_additive_mode_does_not_enqueue_cloud_missing_delete(
    tmp_path: Path,
) -> None:
    stale_local = tmp_path / "stale.md"
    link = SyncLinkItem(
        local_path=str(stale_local),
        cloud_token="doc-missing",
        cloud_type="docx",
        task_id="task-1",
        updated_at=100.0,
        local_hash="hash",
    )
    tombstone_service = FakeTombstoneService()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(
            DriveNode(token="root", name="根目录", type="folder", children=[])
        ),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        link_service=FakeLinkService([link]),
        tombstone_service=tombstone_service,
    )
    status = SyncTaskStatus(task_id="task-1")
    task = SyncTaskItem(
        id="task-1",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner._run_download(task, status, allow_deletes=False)

    assert tombstone_service.created == []


@pytest.mark.asyncio
async def test_run_download_uses_latest_download_docx_callback(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-latest",
                name="主文档",
                type="docx",
                modified_time="1700000000",
            )
        ],
    )
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_uploader=FakeFileUploader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
    )
    task = SyncTaskItem(
        id="task-latest-download-callback",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = SyncTaskStatus(task_id=task.id)

    async def _capture_download_docx(
        document_id: str,
        *,
        docx_service,
        transcoder,
        base_dir: Path | None = None,
        link_map=None,
    ) -> str:
        assert document_id == "doc-latest"
        return "# latest callback"

    runner._download_docx = _capture_download_docx  # type: ignore[method-assign]

    await runner._run_download(task, status, allow_deletes=False)

    assert status.completed_files == 1
    assert (tmp_path / "主文档.md").read_text(encoding="utf-8") == "# latest callback"


@pytest.mark.asyncio
async def test_runner_downloads_docx_and_files(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-1",
                name="设计文档",
                type="docx",
                modified_time="1700000000000",
            ),
            DriveNode(
                token="file-1",
                name="spec.pdf",
                type="file",
                modified_time="1700000000",
            ),
            DriveNode(
                token="folder-1",
                name="子目录",
                type="folder",
                children=[
                    DriveNode(
                        token="doc-2",
                        name="note.docx",
                        type="docx",
                        modified_time="1700000000",
                    )
                ],
            ),
            DriveNode(
                token="sheet-1",
                name="表格",
                type="sheet",
                modified_time="1700000000",
            ),
            DriveNode(
                token="shortcut-1",
                name="快捷方式文件",
                type="shortcut",
                shortcut_info={
                    "target_token": "file-target",
                    "target_type": "file",
                },
                modified_time="1700000000",
            ),
        ],
    )

    downloader = FakeFileDownloader()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=downloader,
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
        export_task_service=FakeExportTaskService(),
    )

    task = SyncTaskItem(
        id="task-1",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    status = runner.get_status(task.id)
    assert status.total_files == 5
    assert status.completed_files == 5
    assert status.skipped_files == 0
    assert status.failed_files == 0
    assert status.state == "success"

    assert (tmp_path / "设计文档.md").exists()
    assert (tmp_path / "spec.pdf").exists()
    assert (tmp_path / "表格.xlsx").exists()
    assert (tmp_path / "子目录" / "note.md").exists()
    assert (tmp_path / "快捷方式文件").exists()
    assert downloader.calls[-1][0] == "file-target"


@pytest.mark.asyncio
async def test_run_download_silences_docx_before_local_write(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-1",
                name="设计文档",
                type="docx",
                modified_time="1700000000000",
            )
        ],
    )
    watcher = FakeWatcher()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=GuardedFileWriter(watcher),
        link_service=FakeLinkService(),
    )
    task = SyncTaskItem(
        id="task-docx-silence",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="full",
        md_sync_mode="download_only",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    runner._watchers[task.id] = watcher  # type: ignore[assignment]
    status = runner.get_status(task.id)

    await runner._run_download(task, status)

    assert (tmp_path / "设计文档.md").exists()
    assert str(tmp_path / "设计文档.md") in {item[0] for item in watcher.silenced}


@pytest.mark.asyncio
async def test_run_download_persists_resource_sync_baseline_for_markdown_assets(
    tmp_path: Path,
) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-1",
                name="设计文档",
                type="docx",
                modified_time="1700000000000",
            )
        ],
    )
    link_service = FakeLinkService()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=ResourceTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=link_service,
    )
    task = SyncTaskItem(
        id="task-docx-resource",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._run_download(task, status, allow_deletes=False)

    assert link_service.items
    persisted = link_service.items[-1]
    assert persisted.local_resource_signature is not None
    assert persisted.resource_sync_revision == persisted.cloud_revision


@pytest.mark.asyncio
async def test_run_download_silences_binary_targets_before_local_write(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="file-1",
                name="spec.pdf",
                type="file",
                modified_time="1700000000",
            ),
            DriveNode(
                token="sheet-1",
                name="表格",
                type="sheet",
                modified_time="1700000000",
            ),
        ],
    )
    watcher = FakeWatcher()
    downloader = GuardedFileDownloader(watcher)
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=downloader,
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
        export_task_service=FakeExportTaskService(),
    )
    task = SyncTaskItem(
        id="task-file-silence",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        md_sync_mode="download_only",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    runner._watchers[task.id] = watcher  # type: ignore[assignment]
    status = runner.get_status(task.id)

    await runner._run_download(task, status)

    silenced = {item[0] for item in watcher.silenced}
    assert str(tmp_path / "spec.pdf") in silenced
    assert str(tmp_path / "表格.xlsx") in silenced


@pytest.mark.asyncio
async def test_runner_download_skips_internal_md_mirror_folder(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-main",
                name="主文档",
                type="docx",
                modified_time="1700000000",
            ),
            DriveNode(
                token="folder-md-mirror",
                name="_LarkSync_MD_Mirror",
                type="folder",
                children=[
                    DriveNode(
                        token="doc-shadow",
                        name="镜像文档",
                        type="docx",
                        modified_time="1700000000",
                    )
                ],
            ),
        ],
    )

    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
    )

    task = SyncTaskItem(
        id="task-skip-md-mirror",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    status = runner.get_status(task.id)
    assert status.total_files == 1
    assert status.completed_files == 1
    assert (tmp_path / "主文档.md").exists()
    assert not (tmp_path / "_LarkSync_MD_Mirror").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("folder_name,ignored_subpaths", [("GENESIS", ["GENESIS"]), ("node_modules", [])])
async def test_runner_download_skips_task_ignored_subpaths(
    tmp_path: Path, folder_name: str, ignored_subpaths: list[str], monkeypatch,
) -> None:
    monkeypatch.setattr(ConfigManager.get().config, "ignore_hidden_cache_paths", True)
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="folder-genesis",
                name=folder_name,
                type="folder",
                children=[
                    DriveNode(
                        token="doc-ignored",
                        name="忽略文档",
                        type="docx",
                        modified_time="1700000000",
                    )
                ],
            ),
            DriveNode(
                token="doc-main",
                name="主文档",
                type="docx",
                modified_time="1700000000",
            ),
        ],
    )

    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
    )

    task = SyncTaskItem(
        id="task-ignore-download",
        name="忽略下载测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        ignored_subpaths=ignored_subpaths,
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    status = runner.get_status(task.id)
    assert status.total_files == 1
    assert status.completed_files == 1
    assert (tmp_path / "主文档.md").exists()
    assert not (tmp_path / folder_name).exists()


async def _exercise_restart_task_restarts_running_task_with_latest_config(tmp_path: Path) -> None:
    runner = SyncTaskRunner()
    releases = [asyncio.Event(), asyncio.Event()]
    seen_ignored_subpaths: list[list[str]] = []
    restarted = asyncio.Event()

    async def fake_download(task: SyncTaskItem, status: SyncTaskStatus, allow_deletes: bool = True) -> None:
        seen_ignored_subpaths.append(list(task.ignored_subpaths))
        index = len(seen_ignored_subpaths) - 1
        if index == 1:
            restarted.set()
        await releases[index].wait()

    runner._run_download = fake_download  # type: ignore[method-assign]
    task = SyncTaskItem(
        id="task-restart-ignore",
        name="忽略目录重启测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    runner.start_task(task)
    await asyncio.sleep(0)
    runner._pending_uploads[task.id] = {str(tmp_path / "queued.md"): time.time()}
    runner.restart_task(
        SyncTaskItem(
            **{
                **task.__dict__,
                "ignored_subpaths": ["GENESIS"],
                "updated_at": 1,
            }
        ),
        reason="忽略目录已更新",
    )
    await asyncio.wait_for(restarted.wait(), timeout=1)
    releases[1].set()
    await asyncio.sleep(0)

    assert seen_ignored_subpaths == [[], ["GENESIS"]]
    assert str(tmp_path / "queued.md") in runner._pending_uploads[task.id]


def test_restart_task_restarts_running_task_with_latest_config(tmp_path: Path) -> None:
    asyncio.run(_exercise_restart_task_restarts_running_task_with_latest_config(tmp_path))


def test_cancel_task_immediately_marks_running_status_cancelled() -> None:
    runner = SyncTaskRunner()
    status = SyncTaskStatus(
        task_id="task-cancel-immediate",
        state="running",
        started_at=time.time() - 1,
    )
    runner._statuses[status.task_id] = status
    runner._running_tasks.add(status.task_id)
    runner._pending_uploads[status.task_id] = {"D:/Docs/a.md": time.time()}
    runner._pending_restarts[status.task_id] = SyncTaskItem(
        id=status.task_id,
        name="待取消任务",
        local_path="D:/Docs",
        cloud_folder_token="folder-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=False,
        created_at=0,
        updated_at=0,
    )

    runner.cancel_task(status.task_id)

    assert status.state == "cancelled"
    assert status.last_error == "任务已取消"
    assert status.finished_at is not None
    assert status.task_id not in runner._running_tasks
    assert status.task_id not in runner._pending_uploads
    assert status.task_id not in runner._pending_restarts


@pytest.mark.asyncio
async def test_runtime_profile_can_disable_task_watcher(tmp_path: Path) -> None:
    config_manager = type(
        "ConfigManagerStub",
        (),
        {"config": type("ConfigStub", (), {"effective_disable_watcher": True})()},
    )()
    runner = SyncTaskRunner(config_manager=config_manager)
    runner._loop = asyncio.get_running_loop()
    task = SyncTaskItem(
        id="watcher-disabled",
        name="快照任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="folder-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="upload_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    runner.ensure_watcher(task)

    assert runner._watchers == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("sync_mode", ["download_only", "bidirectional"])
async def test_runner_additive_download_never_creates_cloud_md_mirror(
    tmp_path: Path,
    sync_mode: str,
) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-main",
                name="主文档",
                type="docx",
                modified_time="1700000000",
            )
        ],
    )

    class DriveWithForbiddenMirror(FakeDriveService):
        def __init__(self, tree: DriveNode) -> None:
            super().__init__(tree)
            self.created_folders: list[tuple[str, str]] = []

        async def list_files(
            self,
            folder_token: str,
            page_token: str | None = None,
            page_size: int = 200,
        ) -> DriveFileList:
            return DriveFileList(files=[], has_more=False, next_page_token=None)

        async def create_folder(self, parent_token: str, name: str) -> str:
            self.created_folders.append((parent_token, name))
            raise RuntimeError(f"创建云端文件夹失败: forbidden. (name={name})")

    drive = DriveWithForbiddenMirror(tree)
    runner = SyncTaskRunner(
        drive_service=drive,
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_uploader=FakeFileUploader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
    )
    task = SyncTaskItem(
        id=f"task-additive-{sync_mode}-md-enhanced",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode=sync_mode,
        update_mode="full",
        md_sync_mode="enhanced",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    status = SyncTaskStatus(task_id=task.id)
    await runner._run_download(task, status, allow_deletes=False)

    assert status.failed_files == 0
    assert status.completed_files == 1
    assert not drive.created_folders
    assert (tmp_path / "主文档.md").exists()


@pytest.mark.asyncio
async def test_runner_download_prefers_persisted_link_when_cloud_has_duplicates(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-old",
                name="重复文档",
                type="docx",
                modified_time="1700000000",
            ),
            DriveNode(
                token="doc-new",
                name="重复文档",
                type="docx",
                modified_time="1800000000",
            ),
        ],
    )
    local_path = tmp_path / "重复文档.md"
    persisted_link = SyncLinkItem(
        local_path=str(local_path),
        cloud_token="doc-old",
        cloud_type="docx",
        task_id="task-dup",
        updated_at=0.0,
    )
    link_service = FakeLinkService([persisted_link])
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=link_service,
    )

    task = SyncTaskItem(
        id="task-dup",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    assert local_path.read_text(encoding="utf-8") == "# doc-old"
    assert any(call[1] == "doc-old" for call in link_service.calls)


@pytest.mark.asyncio
async def test_runner_skips_unchanged_when_persisted(tmp_path: Path) -> None:
    cloud_mtime = 1700000000
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="file-1",
                name="report.pdf",
                type="file",
                modified_time=str(cloud_mtime),
            )
        ],
    )

    local_path = tmp_path / "report.pdf"
    local_path.write_bytes(b"cached")

    persisted = [
        SyncLinkItem(
            local_path=str(local_path),
            cloud_token="file-1",
            cloud_type="file",
            task_id="task-unchanged",
            updated_at=float(cloud_mtime),
        )
    ]

    downloader = FakeFileDownloader()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=downloader,
        file_writer=FileWriter(),
        link_service=FakeLinkService(persisted),
        export_task_service=FakeExportTaskService(),
    )

    task = SyncTaskItem(
        id="task-unchanged",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    status = runner.get_status(task.id)
    assert status.total_files == 1
    assert status.skipped_files == 1
    assert status.completed_files == 0
    assert downloader.calls == []


@pytest.mark.asyncio
async def test_runner_redownloads_docx_when_legacy_sheet_placeholder_present(
    tmp_path: Path,
) -> None:
    cloud_mtime = 1700000000
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-legacy",
                name="历史文档",
                type="docx",
                modified_time=str(cloud_mtime),
            )
        ],
    )

    local_path = tmp_path / "历史文档.md"
    local_path.write_text("阶段清单（sheet_token: legacy_sheet_token）", encoding="utf-8")

    persisted = [
        SyncLinkItem(
            local_path=str(local_path),
            cloud_token="doc-legacy",
            cloud_type="docx",
            task_id="task-legacy",
            local_hash=hashlib.sha256(local_path.read_bytes()).hexdigest(),
            updated_at=float(cloud_mtime),
        )
    ]

    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(persisted),
        export_task_service=FakeExportTaskService(),
    )

    task = SyncTaskItem(
        id="task-legacy",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    status = runner.get_status(task.id)
    assert status.total_files == 1
    assert status.skipped_files == 0
    assert status.completed_files == 1
    assert local_path.read_text(encoding="utf-8") == "# doc-legacy"


@pytest.mark.asyncio
async def test_runner_does_not_repeat_legacy_sheet_placeholder_refresh_for_same_revision(
    tmp_path: Path,
) -> None:
    cloud_mtime = 1700000000
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-legacy",
                name="历史文档",
                type="docx",
                modified_time=str(cloud_mtime),
            )
        ],
    )
    placeholder = "阶段清单（sheet_token: unresolved_sheet）"
    local_path = tmp_path / "历史文档.md"
    local_path.write_text(placeholder, encoding="utf-8")

    persisted = [
        SyncLinkItem(
            local_path=str(local_path),
            cloud_token="doc-legacy",
            cloud_type="docx",
            task_id="task-legacy-loop",
            updated_at=float(cloud_mtime),
        )
    ]

    class PlaceholderTranscoder(FakeTranscoder):
        def __init__(self) -> None:
            self.calls = 0

        async def to_markdown(
            self,
            document_id: str,
            blocks: list[dict],
            *,
            base_dir=None,
            link_map=None,
        ) -> str:
            self.calls += 1
            return placeholder

    transcoder = PlaceholderTranscoder()
    link_service = FakeLinkService(persisted)
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=transcoder,
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=link_service,
        export_task_service=FakeExportTaskService(),
    )
    task = SyncTaskItem(
        id="task-legacy-loop",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)
    first_status = runner.get_status(task.id)

    assert first_status.completed_files == 1
    assert first_status.skipped_files == 0
    assert transcoder.calls == 1
    assert link_service.items[-1].placeholder_refresh_revision is not None

    second_runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=transcoder,
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=link_service,
        export_task_service=FakeExportTaskService(),
    )
    await second_runner.run_task(task)
    second_status = second_runner.get_status(task.id)

    assert second_status.completed_files == 0
    assert second_status.skipped_files == 1
    assert transcoder.calls == 1

    tree.children[0].modified_time = str(cloud_mtime + 10)
    third_runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=transcoder,
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=link_service,
        export_task_service=FakeExportTaskService(),
    )
    await third_runner.run_task(task)
    third_status = third_runner.get_status(task.id)

    assert third_status.completed_files == 1
    assert third_status.skipped_files == 0
    assert transcoder.calls == 2


@pytest.mark.asyncio
async def test_runner_export_retries_with_sub_id(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="bitable-1",
                name="项目表",
                type="bitable",
                url="https://example.feishu.cn/base/abc?table=tbl123",
                modified_time="1700000000",
            )
        ],
    )

    class RetryExportTaskService(FakeExportTaskService):
        async def create_export_task(
            self,
            *,
            file_extension: str,
            file_token: str,
            file_type: str,
            sub_id: str | None = None,
        ):
            self.create_calls.append((file_extension, file_token, file_type, sub_id))
            if sub_id is None:
                raise ExportTaskError("missing sub_id")
            return ExportTaskCreateResult(ticket="ticket-1")

    export_service = RetryExportTaskService()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
        export_task_service=export_service,
    )

    task = SyncTaskItem(
        id="task-subid",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    status = runner.get_status(task.id)
    assert status.failed_files == 0
    assert (tmp_path / "项目表.xlsx").exists()
    assert export_service.create_calls[0][3] is None
    assert export_service.create_calls[1][3] == "tbl123"


@pytest.mark.asyncio
async def test_export_poll_allows_processing_status_2(tmp_path: Path) -> None:
    class SlowExportTaskService(FakeExportTaskService):
        def __init__(self) -> None:
            super().__init__()
            self._calls = 0

        async def get_export_task_result(self, ticket: str, *, file_token: str | None = None):
            self.query_calls.append((ticket, file_token))
            self._calls += 1
            if self._calls < 3:
                return ExportTaskResult(
                    file_extension="xlsx",
                    type="sheet",
                    file_name="表格.xlsx",
                    file_token=None,
                    file_size=None,
                    job_status=2,
                    job_error_msg=None,
                )
            return ExportTaskResult(
                file_extension="xlsx",
                type="sheet",
                file_name="表格.xlsx",
                file_token="exported-token",
                file_size=10,
                job_status=0,
                job_error_msg=None,
            )

    downloader = FakeFileDownloader()
    export_service = SlowExportTaskService()
    runner = SyncTaskRunner(
        export_task_service=export_service,
        file_downloader=downloader,
        export_poll_interval=0,
    )

    await runner._download_exported_file(
        export_task_service=export_service,
        file_downloader=downloader,
        file_token="sheet-1",
        file_type="sheet",
        target_path=tmp_path / "表格.xlsx",
        mtime=0.0,
        export_extension="xlsx",
        export_sub_id=None,
    )

    assert (tmp_path / "表格.xlsx").exists()
    assert downloader.export_calls[0][0] == "exported-token"
    assert export_service.query_calls[-1][0] == "ticket-1"


@pytest.mark.asyncio
async def test_export_poll_raises_on_error_status() -> None:
    class FailedExportTaskService(FakeExportTaskService):
        async def get_export_task_result(self, ticket: str, *, file_token: str | None = None):
            self.query_calls.append((ticket, file_token))
            return ExportTaskResult(
                file_extension="xlsx",
                type="sheet",
                file_name="表格.xlsx",
                file_token=None,
                file_size=None,
                job_status=1,
                job_error_msg="permission denied",
            )

    export_service = FailedExportTaskService()
    runner = SyncTaskRunner(export_task_service=export_service, export_poll_attempts=1)

    with pytest.raises(RuntimeError) as exc:
        await runner._wait_for_export_task(
            export_task_service=export_service,
            ticket="ticket-err",
            file_token="sheet-err",
        )

    assert "导出任务失败" in str(exc.value)


@pytest.mark.asyncio
async def test_runner_fills_sheet_sub_id_when_missing(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="sheet-1",
                name="预算表",
                type="sheet",
                modified_time="1700000000",
            )
        ],
    )

    class DriveWithMeta(FakeDriveService):
        async def batch_query_metas(self, docs, *, with_url=True):  # type: ignore[override]
            return {}

    class RequireSubIdExportTaskService(FakeExportTaskService):
        async def create_export_task(
            self,
            *,
            file_extension: str,
            file_token: str,
            file_type: str,
            sub_id: str | None = None,
        ):
            self.create_calls.append((file_extension, file_token, file_type, sub_id))
            if sub_id is None:
                raise ExportTaskError("missing sub_id")
            return ExportTaskCreateResult(ticket="ticket-1")

    export_service = RequireSubIdExportTaskService()
    sheet_service = FakeSheetService(["sheet-xyz"])
    runner = SyncTaskRunner(
        drive_service=DriveWithMeta(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
        export_task_service=export_service,
        sheet_service=sheet_service,
    )

    task = SyncTaskItem(
        id="task-sheet",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    status = runner.get_status(task.id)
    assert status.failed_files == 0
    assert (tmp_path / "预算表.xlsx").exists()
    assert export_service.create_calls[0][3] is None
    assert export_service.create_calls[1][3] == "sheet-xyz"
    assert sheet_service.calls == ["sheet-1"]


@pytest.mark.asyncio
async def test_bidirectional_skips_download_when_local_file_is_newer(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="doc-1",
                name="设计文档",
                type="docx",
                modified_time="1000",
            )
        ],
    )
    local_file = tmp_path / "设计文档.md"
    local_file.write_text("# local newer", encoding="utf-8")
    os.utime(local_file, (2000.0, 2000.0))

    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
    )

    task = SyncTaskItem(
        id="task-2",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)
    await runner._run_download(task, status)

    assert local_file.read_text(encoding="utf-8") == "# local newer"
    assert status.total_files == 1
    assert status.completed_files == 0
    assert status.skipped_files == 1
    assert status.last_files[-1].message == "本地较新，跳过下载"


def test_parse_mtime_supports_iso8601() -> None:
    ts = _parse_mtime("2025-01-02T03:04:05Z")
    assert abs(ts - 1735787045) < 1.0


def test_parse_mtime_supports_ms_string() -> None:
    assert _parse_mtime("1700000000000") == 1700000000.0


def test_merge_synced_link_map_only_uses_existing_paths(tmp_path: Path) -> None:
    tree_target = tmp_path / "tree.md"
    tree_target.write_text("# tree", encoding="utf-8")
    synced_target = tmp_path / "external.md"
    synced_target.write_text("# external", encoding="utf-8")
    missing_target = tmp_path / "missing.md"

    merged = _merge_synced_link_map(
        {"doccn-in-tree": tree_target},
        [
            SyncLinkItem(
                local_path=str(synced_target),
                cloud_token="doccn-external",
                cloud_type="docx",
                task_id="task-a",
                updated_at=0.0,
            ),
            SyncLinkItem(
                local_path=str(missing_target),
                cloud_token="doccn-missing",
                cloud_type="docx",
                task_id="task-a",
                updated_at=0.0,
            ),
            SyncLinkItem(
                local_path=str(tmp_path / "override.md"),
                cloud_token="doccn-in-tree",
                cloud_type="docx",
                task_id="task-a",
                updated_at=0.0,
            ),
        ],
    )

    assert merged["doccn-in-tree"] == tree_target
    assert merged["doccn-external"] == synced_target
    assert "doccn-missing" not in merged


@pytest.mark.asyncio
async def test_runner_sanitizes_invalid_names(tmp_path: Path) -> None:
    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="folder-1",
                name="项目:资料",
                type="folder",
                children=[
                    DriveNode(
                        token="doc-1",
                        name='报告 "A"',
                        type="docx",
                        modified_time="1700000000",
                    ),
                    DriveNode(
                        token="file-1",
                        name="data:2026.csv",
                        type="file",
                        modified_time="1700000000",
                    ),
                ],
            )
        ],
    )

    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(),
    )

    task = SyncTaskItem(
        id="task-sanitize",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    await runner.run_task(task)

    assert (tmp_path / "项目_资料" / "报告 _A_.md").exists()
    assert (tmp_path / "项目_资料" / "data_2026.csv").exists()


@pytest.mark.asyncio
async def test_handle_local_event_calls_upload_with_all_dependencies(tmp_path: Path) -> None:
    tree = DriveNode(token="root", name="root", type="folder")
    drive_service = FakeDriveService(tree)
    file_uploader = FakeFileUploader()
    import_task_service = FakeImportTaskService()
    runner = SyncTaskRunner(
        drive_service=drive_service,
        docx_service=FakeDocxService(),
        file_uploader=file_uploader,
        import_task_service=import_task_service,
        link_service=FakeLinkService(),
    )
    task = SyncTaskItem(
        id="task-evt",
        name="测试任务",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    path = tmp_path / "demo.md"
    path.write_text("# demo", encoding="utf-8")
    event = FileChangeEvent(
        event_type="modified",
        src_path=str(path),
        dest_path=None,
        timestamp=0.0,
    )
    captured: dict[str, tuple] = {}

    async def _capture_upload_path(*args):
        captured["args"] = args

    runner._upload_path = _capture_upload_path  # type: ignore[method-assign]

    await runner._handle_local_event(task, event)

    pending = runner._pending_uploads.get(task.id)
    assert pending is not None
    assert pending[str(path)] == 0.0
    status = runner.get_status(task.id)
    assert status.last_files == []


@pytest.mark.asyncio
async def test_run_upload_paths_uses_latest_upload_callback(tmp_path: Path) -> None:
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(DriveNode(token="root", name="root", type="folder")),
        docx_service=FakeDocxService(),
        file_uploader=FakeFileUploader(),
        import_task_service=FakeImportTaskService(),
        link_service=FakeLinkService(),
    )
    task = SyncTaskItem(
        id="task-upload-paths",
        name="上传路径测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = SyncTaskStatus(task_id=task.id)
    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    first.write_text("# first", encoding="utf-8")
    second.write_text("# second", encoding="utf-8")
    captured: list[tuple[str, bool]] = []

    async def _capture_upload_path(
        task_arg,
        status_arg,
        path_arg,
        docx_service,
        file_uploader,
        drive_service,
        import_task_service,
        *,
        force: bool = False,
    ) -> None:
        assert task_arg is task
        assert status_arg is status
        captured.append((path_arg.name, force))

    runner._upload_path = _capture_upload_path  # type: ignore[method-assign]

    await runner._run_upload_paths(
        task,
        status,
        [first, second],
        allow_deletes=False,
        force_paths={str(second)},
    )

    assert status.total_files == 2
    assert captured == [("first.md", False), ("second.md", True)]


@pytest.mark.asyncio
async def test_handle_local_event_queues_change_without_persisting_transient_event(
    tmp_path: Path,
) -> None:
    store = SyncEventStore(tmp_path / "sync-events.jsonl")
    runner = SyncTaskRunner(link_service=FakeLinkService(), event_store=store)
    task = SyncTaskItem(
        id="task-queued-run",
        name="队列运行测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    runner._statuses[task.id] = SyncTaskStatus(
        task_id=task.id,
        state="running",
        current_run_id="run-queued",
    )
    path = tmp_path / "queued.md"
    path.write_text("# queued", encoding="utf-8")

    await runner._handle_local_event(
        task,
        FileChangeEvent(
            event_type="modified",
            src_path=str(path),
            dest_path=None,
            timestamp=123.0,
        ),
    )

    assert runner._pending_uploads[task.id][str(path)] == 123.0
    assert list(store.iter_records()) == []


@pytest.mark.asyncio
async def test_handle_moved_file_replaces_pending_source_with_destination(
    tmp_path: Path,
) -> None:
    runner = SyncTaskRunner(link_service=FakeLinkService())
    task = SyncTaskItem(
        id="task-move-file",
        name="文件移动测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    source = tmp_path / "old.md"
    destination = tmp_path / "archive" / "new.md"
    destination.parent.mkdir()
    destination.write_text("# moved", encoding="utf-8")
    runner.queue_local_change(task.id, source, changed_at=100.0)

    await runner._handle_local_event(
        task,
        FileChangeEvent(
            event_type="moved",
            src_path=str(source),
            dest_path=str(destination),
            timestamp=123.0,
        ),
    )

    pending = runner._pending_uploads[task.id]
    assert str(source) not in pending
    assert pending[str(destination)] == 123.0


@pytest.mark.asyncio
async def test_handle_moved_directory_rebases_pending_descendants(
    tmp_path: Path,
) -> None:
    runner = SyncTaskRunner(link_service=FakeLinkService())
    task = SyncTaskItem(
        id="task-move-directory",
        name="目录移动测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    source = tmp_path / "source"
    destination = tmp_path / "archive" / "source"
    moved_file = destination / "nested" / "document.md"
    moved_file.parent.mkdir(parents=True)
    moved_file.write_text("# moved", encoding="utf-8")
    runner.queue_local_change(
        task.id,
        source / "nested" / "document.md",
        changed_at=100.0,
    )

    await runner._handle_local_event(
        task,
        FileChangeEvent(
            event_type="moved",
            src_path=str(source),
            dest_path=str(destination),
            timestamp=123.0,
            is_directory=True,
        ),
    )

    pending = runner._pending_uploads[task.id]
    assert str(source / "nested" / "document.md") not in pending
    assert pending[str(moved_file)] == 123.0


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", ["~$会议纪要.docx", "project/node_modules/pkg/index.js"])
async def test_handle_local_event_ignores_temporary_files(tmp_path: Path, relative: str, monkeypatch) -> None:
    monkeypatch.setattr(ConfigManager.get().config, "ignore_hidden_cache_paths", True)
    runner = SyncTaskRunner(link_service=FakeLinkService())
    task = SyncTaskItem(
        id="task-temp-event",
        name="临时文件事件测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("temp", encoding="utf-8")
    event = FileChangeEvent(
        event_type="created",
        src_path=str(path),
        dest_path=None,
        timestamp=123.0,
    )

    await runner._handle_local_event(task, event)

    assert runner._pending_uploads.get(task.id) in (None, {})
    assert runner.get_status(task.id).last_files == []


@pytest.mark.asyncio
async def test_scan_for_unlinked_files_skips_temporary_files(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(ConfigManager.get().config, "ignore_hidden_cache_paths", True)
    runner = SyncTaskRunner(link_service=FakeLinkService())
    task = SyncTaskItem(
        id="task-temp-scan",
        name="临时文件扫描测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    temp_path = tmp_path / "draft.md.tmp"
    temp_path.write_text("temp", encoding="utf-8")
    real_path = tmp_path / "正式文档.md"
    real_path.write_text("# real", encoding="utf-8")
    empty_marker = tmp_path / "package_marker"
    empty_marker.write_bytes(b"")
    dependency = tmp_path / "project/node_modules/pkg/index.js"
    dependency.parent.mkdir(parents=True)
    dependency.write_text("dependency", encoding="utf-8")

    queued = await runner._scan_for_unlinked_files(task)

    pending = runner._pending_uploads.get(task.id)
    assert queued == 1
    assert pending is not None
    assert str(real_path) in pending
    assert str(temp_path) not in pending
    assert str(empty_marker) not in pending
    assert str(dependency) not in pending


@pytest.mark.asyncio
async def test_scan_for_unlinked_files_loads_task_links_once(tmp_path: Path) -> None:
    linked_path = tmp_path / "linked.md"
    linked_path.write_text("# linked", encoding="utf-8")
    unlinked_path = tmp_path / "unlinked.md"
    unlinked_path.write_text("# unlinked", encoding="utf-8")

    class CountingLinkService(FakeLinkService):
        def __init__(self) -> None:
            super().__init__(
                persisted=[
                    SyncLinkItem(
                        local_path=str(linked_path),
                        cloud_token="doc-token",
                        cloud_type="docx",
                        task_id="task-bulk-scan",
                        updated_at=0.0,
                    )
                ]
            )
            self.list_calls = 0
            self.get_calls = 0

        async def list_by_task(self, task_id: str):
            self.list_calls += 1
            return await super().list_by_task(task_id)

        async def get_by_local_path(self, local_path: str):
            self.get_calls += 1
            return await super().get_by_local_path(local_path)

    link_service = CountingLinkService()
    runner = SyncTaskRunner(link_service=link_service)
    task = SyncTaskItem(
        id="task-bulk-scan",
        name="批量扫描测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )

    queued = await runner._scan_for_unlinked_files(task)

    assert queued == 1
    assert link_service.list_calls == 1
    assert link_service.get_calls == 0
    assert str(unlinked_path) in runner._pending_uploads[task.id]
    assert str(linked_path) not in runner._pending_uploads[task.id]


@pytest.mark.asyncio
async def test_scheduled_upload_skips_initial_scan_while_task_is_running(
    tmp_path: Path,
) -> None:
    class CountingLinkService(FakeLinkService):
        def __init__(self) -> None:
            super().__init__()
            self.list_calls = 0

        async def list_by_task(self, task_id: str):
            self.list_calls += 1
            return []

    link_service = CountingLinkService()
    runner = SyncTaskRunner(link_service=link_service)
    task = SyncTaskItem(
        id="task-running-scan",
        name="运行中跳过扫描测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    runner._running_tasks.add(task.id)

    await runner.run_scheduled_upload(task)

    assert link_service.list_calls == 0
    assert task.id not in runner._initial_upload_scanned


@pytest.mark.asyncio
async def test_run_summary_writes_are_serialized_across_tasks(tmp_path: Path) -> None:
    class ConcurrentRunService:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0

        async def start_run(self, **kwargs) -> None:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1

    run_service = ConcurrentRunService()
    runner = SyncTaskRunner(run_service=run_service)
    tasks = [
        SyncTaskItem(
            id=f"task-write-{index}",
            name=f"摘要写入 {index}",
            local_path=tmp_path.as_posix(),
            cloud_folder_token=f"root-token-{index}",
            cloud_folder_name=None,
            base_path=None,
            sync_mode="download_only",
            update_mode="auto",
            enabled=True,
            created_at=0,
            updated_at=0,
        )
        for index in range(2)
    ]
    statuses = [
        SyncTaskStatus(
            task_id=task.id,
            state="running",
            current_run_id=f"run-{index}",
            started_at=1.0,
            trigger_source="scheduled_download",
        )
        for index, task in enumerate(tasks)
    ]

    await asyncio.gather(
        *(runner._persist_run_started(task, status) for task, status in zip(tasks, statuses))
    )

    assert run_service.max_active == 1


@pytest.mark.asyncio
async def test_scheduled_download_without_changes_does_not_persist_run_or_events(
    tmp_path: Path,
) -> None:
    class CapturingRunService:
        def __init__(self) -> None:
            self.started: list[dict] = []
            self.finished: list[dict] = []

        async def start_run(self, **kwargs) -> None:
            self.started.append(kwargs)

        async def finish_run(self, **kwargs) -> None:
            self.finished.append(kwargs)

    run_service = CapturingRunService()
    store = SyncEventStore(tmp_path / "events.jsonl")
    runner = SyncTaskRunner(event_store=store, run_service=run_service)
    task = SyncTaskItem(
        id="task-empty-check",
        name="无变化检测",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
        last_run_at=time.time(),
    )

    async def _no_download(*args, **kwargs) -> None:
        return None

    runner._run_download = _no_download  # type: ignore[method-assign]

    await runner.run_scheduled_download(task)

    assert run_service.started == []
    assert run_service.finished == []
    assert list(store.iter_records()) == []
    snapshot = runner.get_status(task.id).runtime.snapshot()
    assert snapshot.execution_id
    assert not snapshot.active
    assert snapshot.processed_total == 0


@pytest.mark.asyncio
async def test_scheduled_download_creates_run_when_first_real_activity_arrives(
    tmp_path: Path,
) -> None:
    class CapturingRunService:
        def __init__(self) -> None:
            self.started: list[dict] = []
            self.finished: list[dict] = []

        async def start_run(self, **kwargs) -> None:
            self.started.append(kwargs)

        async def finish_run(self, **kwargs) -> None:
            self.finished.append(kwargs)

    run_service = CapturingRunService()
    store = SyncEventStore(tmp_path / "events.jsonl")
    runner = SyncTaskRunner(event_store=store, run_service=run_service)
    task = SyncTaskItem(
        id="task-active-check",
        name="发现变化检测",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
        last_run_at=time.time(),
    )

    async def _download_with_change(task_arg, status_arg, **kwargs) -> None:
        runner._record_event(
            status_arg,
            SyncFileEvent(path=str(tmp_path / "note.md"), status="downloaded"),
            task_arg,
        )

    runner._run_download = _download_with_change  # type: ignore[method-assign]

    await runner.run_scheduled_download(task)
    await asyncio.sleep(0)

    assert len(run_service.started) == 1
    assert len(run_service.finished) == 1
    records = list(store.iter_records())
    assert [record.status for record in records] == ["started", "downloaded", "success"]
    assert all(record.run_id for record in records)


@pytest.mark.asyncio
async def test_scheduled_download_records_preflight_error_before_run_summary(
    tmp_path: Path,
) -> None:
    class CapturingRunService:
        def __init__(self) -> None:
            self.started: list[dict] = []
            self.finished: list[dict] = []

        async def start_run(self, **kwargs) -> None:
            self.started.append(kwargs)

        async def finish_run(self, **kwargs) -> None:
            self.finished.append(kwargs)

    run_service = CapturingRunService()
    store = SyncEventStore(tmp_path / "events.jsonl")
    runner = SyncTaskRunner(event_store=store, run_service=run_service)
    task = SyncTaskItem(
        id="task-auth-failure",
        name="授权失败检测",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
        last_run_at=time.time(),
    )

    async def _failed_download(*args, **kwargs) -> None:
        raise RuntimeError(
            "refresh token is invalid, it may has been used (code=20026)"
        )

    runner._run_download = _failed_download  # type: ignore[method-assign]

    await runner.run_scheduled_download(task)
    await runner._flush_pending_events_now()

    records = list(store.iter_records())
    assert [record.status for record in records] == ["started", "failed", "failed"]
    assert records[1].message == (
        "refresh token is invalid, it may has been used (code=20026)"
    )
    assert records[2].message == "完成: total=0 ok=0 failed=0 skipped=0"
    assert len(run_service.started) == 1
    assert len(run_service.finished) == 1
    assert run_service.finished[0]["last_error"] == records[1].message


def test_should_ignore_path_skips_embedded_figure_source_dirs(tmp_path: Path) -> None:
    runner = SyncTaskRunner(link_service=FakeLinkService())
    task = SyncTaskItem(
        id="task-ignore-figures",
        name="忽略插图目录测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    figure_path = tmp_path / "figures" / "fig-2-1.drawio.png"
    figure_path.parent.mkdir()
    figure_path.write_bytes(b"img")
    embed_path = tmp_path / "插图" / "fig-2-1.drawio.svg"
    embed_path.parent.mkdir()
    embed_path.write_text("<svg/>", encoding="utf-8")

    assert runner._should_ignore_path(task, figure_path) is True
    assert runner._should_ignore_path(task, embed_path) is True


def test_should_ignore_path_skips_task_specific_ignored_subpaths(tmp_path: Path) -> None:
    runner = SyncTaskRunner(link_service=FakeLinkService())
    task = SyncTaskItem(
        id="task-ignore-custom",
        name="忽略自定义目录测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        ignored_subpaths=["node_modules", ".git"],
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    node_module_file = tmp_path / "node_modules" / "pkg" / "index.d.ts"
    node_module_file.parent.mkdir(parents=True)
    node_module_file.write_text("export {};", encoding="utf-8")
    git_file = tmp_path / ".git" / "objects" / "ab" / "123"
    git_file.parent.mkdir(parents=True)
    git_file.write_text("blob", encoding="utf-8")
    normal_file = tmp_path / "docs" / "note.md"
    normal_file.parent.mkdir(parents=True)
    normal_file.write_text("# note", encoding="utf-8")

    assert runner._should_ignore_path(task, node_module_file) is True
    assert runner._should_ignore_path(task, git_file) is True
    assert runner._should_ignore_path(task, normal_file) is False


def test_should_ignore_path_skips_hidden_and_pycache_paths_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    try:
        runner = SyncTaskRunner(link_service=FakeLinkService())
        task = SyncTaskItem(
            id="task-ignore-hidden-default",
            name="默认隐藏路径忽略测试",
            local_path=tmp_path.as_posix(),
            cloud_folder_token="root-token",
            cloud_folder_name=None,
            base_path=None,
            sync_mode="bidirectional",
            update_mode="auto",
            enabled=True,
            created_at=0,
            updated_at=0,
        )
        hidden_dir_file = tmp_path / ".docx_tools" / "cache" / "REQUESTED"
        hidden_dir_file.parent.mkdir(parents=True)
        hidden_dir_file.write_text("", encoding="utf-8")
        hidden_file = tmp_path / "docs" / ".env"
        hidden_file.parent.mkdir(parents=True)
        hidden_file.write_text("TOKEN=demo", encoding="utf-8")
        pycache_file = tmp_path / "pkg" / "__pycache__" / "module.cpython-310.pyc"
        pycache_file.parent.mkdir(parents=True)
        pycache_file.write_bytes(b"pyc")
        normal_file = tmp_path / "docs" / "note.md"
        normal_file.write_text("# note", encoding="utf-8")

        assert runner._should_ignore_path(task, hidden_dir_file) is True
        assert runner._should_ignore_path(task, hidden_file) is True
        assert runner._should_ignore_path(task, pycache_file) is True
        assert runner._should_ignore_path(task, normal_file) is False
    finally:
        ConfigManager.reset()


def test_should_ignore_path_allows_hidden_and_pycache_paths_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text('{"ignore_hidden_cache_paths": false}', encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    try:
        runner = SyncTaskRunner(link_service=FakeLinkService())
        task = SyncTaskItem(
            id="task-ignore-hidden-disabled",
            name="隐藏路径忽略关闭测试",
            local_path=tmp_path.as_posix(),
            cloud_folder_token="root-token",
            cloud_folder_name=None,
            base_path=None,
            sync_mode="bidirectional",
            update_mode="auto",
            enabled=True,
            created_at=0,
            updated_at=0,
        )
        hidden_dir_file = tmp_path / ".docx_tools" / "cache" / "REQUESTED"
        hidden_dir_file.parent.mkdir(parents=True)
        hidden_dir_file.write_text("", encoding="utf-8")
        pycache_file = tmp_path / "pkg" / "__pycache__" / "module.cpython-310.pyc"
        pycache_file.parent.mkdir(parents=True)
        pycache_file.write_bytes(b"pyc")

        assert runner._should_ignore_path(task, hidden_dir_file) is False
        assert runner._should_ignore_path(task, pycache_file) is False
    finally:
        ConfigManager.reset()


@pytest.mark.asyncio
async def test_run_scheduled_upload_waits_until_file_is_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = SyncTaskRunner(link_service=FakeLinkService())
    task = SyncTaskItem(
        id="task-quiet",
        name="静默窗口测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    path = tmp_path / "note.md"
    path.write_text("# note", encoding="utf-8")
    runner.queue_local_change(task.id, path, changed_at=100.0)
    runner._initial_upload_scanned.add(task.id)
    uploads: list[list[str]] = []

    async def _capture_upload_paths(task_arg, status_arg, paths, *, claim):
        assert all(claim(path) for path in paths)
        uploads.append([str(item) for item in paths])

    async def _no_pending_tombstones(task_id: str) -> bool:
        return False

    runner._run_upload_paths = _capture_upload_paths  # type: ignore[method-assign]
    runner._has_pending_tombstones = _no_pending_tombstones  # type: ignore[method-assign]

    monkeypatch.setattr("src.services.sync_runner.time.time", lambda: 101.5)
    await runner.run_scheduled_upload(task)
    assert uploads == []
    pending = runner._pending_uploads.get(task.id)
    assert pending is not None and str(path) in pending

    monkeypatch.setattr("src.services.sync_runner.time.time", lambda: 102.1)
    await runner.run_scheduled_upload(task)
    assert uploads == [[str(path)]]
    pending = runner._pending_uploads.get(task.id)
    assert pending is not None and str(path) not in pending


@pytest.mark.asyncio
async def test_run_scheduled_upload_clears_current_run_id_after_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _NoopRunService:
        async def start_run(self, **kwargs) -> None:
            return None

        async def finish_run(self, **kwargs) -> None:
            return None

    store = SyncEventStore(tmp_path / "events.jsonl")
    runner = SyncTaskRunner(event_store=store, run_service=_NoopRunService(), link_service=FakeLinkService())
    task = SyncTaskItem(
        id="task-run-clear",
        name="运行收尾测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    path = tmp_path / "note.md"
    path.write_text("# note", encoding="utf-8")
    runner.queue_local_change(task.id, path, changed_at=100.0)
    runner._initial_upload_scanned.add(task.id)

    async def _capture_upload_paths(task_arg, status_arg, paths, *, claim):
        assert all(claim(path) for path in paths)
        return None

    async def _no_pending_tombstones(task_id: str) -> bool:
        return False

    runner._run_upload_paths = _capture_upload_paths  # type: ignore[method-assign]
    runner._has_pending_tombstones = _no_pending_tombstones  # type: ignore[method-assign]

    monkeypatch.setattr("src.services.sync_runner.time.time", lambda: 102.1)
    await runner.run_scheduled_upload(task)

    status = runner._statuses[task.id]
    assert status.state == "success"
    assert status.current_run_id is None

    queued_path = tmp_path / "queued.md"
    queued_path.write_text("# queued", encoding="utf-8")
    await runner._handle_local_event(
        task,
        FileChangeEvent(
            event_type="modified",
            src_path=str(queued_path),
            dest_path=None,
            timestamp=123.0,
        ),
    )

    assert runner._pending_uploads[task.id][str(queued_path)] == 123.0
    assert all(record.status != "queued" for record in store.iter_records())


@pytest.mark.asyncio
async def test_scheduled_upload_filters_paths_with_unchanged_local_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "unchanged.md"
    path.write_text("# unchanged", encoding="utf-8")
    stat = path.stat()
    link_service = FakeLinkService(
        [
            SyncLinkItem(
                local_path=str(path),
                cloud_token="doc-unchanged",
                cloud_type="docx",
                task_id="task-fast-filter",
                updated_at=100.0,
                local_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
                local_size=stat.st_size,
                local_mtime=stat.st_mtime,
            )
        ]
    )
    runner = SyncTaskRunner(link_service=link_service)
    task = SyncTaskItem(
        id="task-fast-filter",
        name="签名快速过滤",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="upload_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    runner.queue_local_change(task.id, path, changed_at=100.0)
    runner._initial_upload_scanned.add(task.id)
    uploads: list[list[str]] = []

    async def _capture_upload_paths(task_arg, status_arg, paths, *, claim):
        assert all(claim(path) for path in paths)
        uploads.append([str(item) for item in paths])

    async def _no_pending_tombstones(task_id: str) -> bool:
        return False

    runner._run_upload_paths = _capture_upload_paths  # type: ignore[method-assign]
    runner._has_pending_tombstones = _no_pending_tombstones  # type: ignore[method-assign]
    monkeypatch.setattr("src.services.sync_runner.time.time", lambda: 102.1)

    await runner.run_scheduled_upload(task)

    assert uploads == []
    assert runner._statuses.get(task.id) is None


@pytest.mark.asyncio
async def test_persist_run_finished_allows_service_to_infer_empty_activity() -> None:
    captured: dict[str, object] = {}

    class _RunService:
        async def finish_run(self, **kwargs) -> None:
            captured.update(kwargs)

    runner = SyncTaskRunner(run_service=_RunService())
    task = SyncTaskItem(
        id="task-empty-run",
        name="空运行分类",
        local_path="F:/empty",
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="upload_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = SyncTaskStatus(
        task_id=task.id,
        state="success",
        current_run_id="run-empty",
        trigger_source="scheduled_upload",
        started_at=10.0,
        finished_at=11.0,
    )

    await runner._persist_run_finished(task, status)

    assert "run_kind" not in captured
    assert "has_activity" not in captured


@pytest.mark.asyncio
async def test_handle_local_deleted_event_creates_tombstone(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    local_path = tmp_path / "to-delete.md"
    local_path.write_text("# data", encoding="utf-8")
    link = SyncLinkItem(
        local_path=str(local_path),
        cloud_token="doc-1",
        cloud_type="docx",
        task_id="task-del",
        updated_at=100.0,
    )
    link_service = FakeLinkService([link])
    tombstone_service = FakeTombstoneService()
    runner = SyncTaskRunner(
        link_service=link_service,
        tombstone_service=tombstone_service,
        drive_service=FakeDriveService(DriveNode(token="root", name="root", type="folder")),
    )
    task = SyncTaskItem(
        id="task-del",
        name="删除测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    local_path.unlink()
    event = FileChangeEvent(
        event_type="deleted",
        src_path=str(local_path),
        dest_path=None,
        timestamp=0.0,
    )

    await runner._handle_local_event(task, event)

    assert tombstone_service.created
    assert tombstone_service.created[0]["source"] == "local"
    assert tombstone_service.created[0]["local_path"] == str(local_path)


@pytest.mark.asyncio
async def test_handle_local_deleted_folder_event_creates_folder_tombstone(
    tmp_path: Path, monkeypatch
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    folder_path = tmp_path / "待删除目录"
    folder_path.mkdir()
    link = SyncLinkItem(
        local_path=str(folder_path),
        cloud_token="fld-delete",
        cloud_type="folder",
        task_id="task-folder-del",
        updated_at=100.0,
    )
    link_service = FakeLinkService([link])
    tombstone_service = FakeTombstoneService()
    runner = SyncTaskRunner(
        link_service=link_service,
        tombstone_service=tombstone_service,
        drive_service=FakeDriveService(DriveNode(token="root", name="root", type="folder")),
    )
    task = SyncTaskItem(
        id="task-folder-del",
        name="文件夹删除测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        delete_policy="safe",
        delete_grace_minutes=0,
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    folder_path.rmdir()
    event = FileChangeEvent(
        event_type="deleted",
        src_path=str(folder_path),
        dest_path=None,
        timestamp=0.0,
        is_directory=True,
    )

    await runner._handle_local_event(task, event)

    assert tombstone_service.created
    assert tombstone_service.created[0]["source"] == "local"
    assert tombstone_service.created[0]["local_path"] == str(folder_path)
    assert tombstone_service.created[0]["cloud_token"] == "fld-delete"
    assert tombstone_service.created[0]["cloud_type"] == "folder"


@pytest.mark.asyncio
async def test_run_download_enqueues_cloud_missing_delete(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    tree = DriveNode(token="root", name="根目录", type="folder", children=[])
    stale_local = tmp_path / "stale.md"
    stale_local.write_text("# stale", encoding="utf-8")
    persisted = [
        SyncLinkItem(
            local_path=str(stale_local),
            cloud_token="doc-stale",
            cloud_type="docx",
            task_id="task-cloud-del",
            updated_at=100.0,
        )
    ]
    tombstone_service = FakeTombstoneService()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(persisted),
        tombstone_service=tombstone_service,
    )
    task = SyncTaskItem(
        id="task-cloud-del",
        name="云端删除测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)
    await runner._run_download(task, status)

    assert tombstone_service.created
    assert tombstone_service.created[0]["source"] == "cloud"
    assert tombstone_service.created[0]["local_path"] == str(stale_local)


@pytest.mark.asyncio
async def test_run_download_persists_cloud_folder_link(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    tree = DriveNode(
        token="root",
        name="根目录",
        type="folder",
        children=[
            DriveNode(
                token="fld-empty",
                name="空目录",
                type="folder",
                parent_token="root-token",
                children=[],
            )
        ],
    )
    link_service = FakeLinkService()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=link_service,
        tombstone_service=FakeTombstoneService(),
    )
    task = SyncTaskItem(
        id="task-folder-link",
        name="云端目录映射测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._run_download(task, status)

    local_folder = tmp_path / "空目录"
    assert local_folder.is_dir()
    links = await link_service.list_by_task(task.id)
    assert len(links) == 1
    assert links[0].local_path == str(local_folder)
    assert links[0].cloud_token == "fld-empty"
    assert links[0].cloud_type == "folder"


@pytest.mark.asyncio
async def test_run_download_enqueues_single_cloud_missing_folder_delete(
    tmp_path: Path, monkeypatch
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    tree = DriveNode(token="root", name="根目录", type="folder", children=[])
    stale_folder = tmp_path / "stale-folder"
    stale_child = stale_folder / "doc.md"
    stale_folder.mkdir()
    stale_child.write_text("# stale", encoding="utf-8")
    persisted = [
        SyncLinkItem(
            local_path=str(stale_folder),
            cloud_token="fld-stale",
            cloud_type="folder",
            task_id="task-cloud-folder-del",
            updated_at=100.0,
        ),
        SyncLinkItem(
            local_path=str(stale_child),
            cloud_token="doc-stale",
            cloud_type="docx",
            task_id="task-cloud-folder-del",
            updated_at=100.0,
        ),
    ]
    tombstone_service = FakeTombstoneService()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(persisted),
        tombstone_service=tombstone_service,
    )
    task = SyncTaskItem(
        id="task-cloud-folder-del",
        name="云端文件夹删除测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._run_download(task, status)

    assert len(tombstone_service.created) == 1
    assert tombstone_service.created[0]["source"] == "cloud"
    assert tombstone_service.created[0]["local_path"] == str(stale_folder)
    assert tombstone_service.created[0]["cloud_token"] == "fld-stale"
    assert tombstone_service.created[0]["cloud_type"] == "folder"


@pytest.mark.asyncio
async def test_run_download_does_not_enqueue_cloud_missing_delete_for_ignored_path(
    tmp_path: Path, monkeypatch
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    tree = DriveNode(token="root", name="根目录", type="folder", children=[])
    ignored_local = tmp_path / "GENESIS" / "stale.md"
    ignored_local.parent.mkdir(parents=True)
    ignored_local.write_text("# stale", encoding="utf-8")
    persisted = [
        SyncLinkItem(
            local_path=str(ignored_local),
            cloud_token="doc-stale",
            cloud_type="docx",
            task_id="task-cloud-ignore",
            updated_at=100.0,
        )
    ]
    tombstone_service = FakeTombstoneService()
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(tree),
        docx_service=FakeDocxService(),
        transcoder=FakeTranscoder(),
        file_downloader=FakeFileDownloader(),
        file_writer=FileWriter(),
        link_service=FakeLinkService(persisted),
        tombstone_service=tombstone_service,
    )
    task = SyncTaskItem(
        id="task-cloud-ignore",
        name="云端删除忽略测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        ignored_subpaths=["GENESIS"],
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._run_download(task, status)

    assert tombstone_service.created == []


@pytest.mark.asyncio
async def test_process_pending_deletes_cancels_ignored_cloud_tombstone(tmp_path: Path) -> None:
    ignored_local = tmp_path / "GENESIS" / "stale.md"
    ignored_local.parent.mkdir(parents=True)
    ignored_local.write_text("# stale", encoding="utf-8")
    tombstone_service = FakeTombstoneService()
    await tombstone_service.create_or_refresh(
        task_id="task-ignore-pending",
        local_path=str(ignored_local),
        cloud_token="doc-stale",
        cloud_type="docx",
        source="cloud",
        reason="检测到云端已删除",
        expire_at=0.0,
    )
    runner = SyncTaskRunner(
        drive_service=FakeDriveService(
            DriveNode(token="root", name="根目录", type="folder", children=[])
        ),
        tombstone_service=tombstone_service,
        link_service=FakeLinkService(),
    )
    task = SyncTaskItem(
        id="task-ignore-pending",
        name="忽略删除兜底测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="download_only",
        update_mode="auto",
        ignored_subpaths=["GENESIS"],
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._process_pending_deletes(
        task=task,
        status=status,
        drive_service=runner._drive_service or FakeDriveService(
            DriveNode(token="root", name="根目录", type="folder", children=[])
        ),
    )

    assert tombstone_service.marked
    assert tombstone_service.marked[0][1] == "cancelled"
    assert tombstone_service.marked[0][2] == "路径已加入忽略目录"
    assert ignored_local.exists()


@pytest.mark.asyncio
async def test_process_pending_deletes_deletes_cloud_folder_and_cleans_descendant_links(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    folder_path = tmp_path / "gone-folder"
    child_path = folder_path / "child.md"
    link_service = FakeLinkService(
        [
            SyncLinkItem(
                local_path=str(folder_path),
                cloud_token="fld-to-delete",
                cloud_type="folder",
                task_id="task-folder-delete",
                updated_at=10.0,
            ),
            SyncLinkItem(
                local_path=str(child_path),
                cloud_token="doc-child",
                cloud_type="docx",
                task_id="task-folder-delete",
                updated_at=10.0,
            ),
        ]
    )
    tombstone_service = FakeTombstoneService()
    await tombstone_service.create_or_refresh(
        task_id="task-folder-delete",
        local_path=str(folder_path),
        cloud_token="fld-to-delete",
        cloud_type="folder",
        source="local",
        reason="test",
        expire_at=0.0,
    )

    class DriveWithDelete(FakeDriveService):
        async def list_files(self, folder_token, **kwargs):
            if folder_token == "fld-to-delete":
                # The remote child has already gone; a nonempty response here
                # would need independent descendant membership evidence.
                return DriveFileList(files=[])
            return DriveFileList(files=[DriveFile(token="fld-to-delete",type="folder",name=folder_path.name)])

        def __init__(self) -> None:
            super().__init__(DriveNode(token="root", name="root", type="folder"))
            self.deleted: list[tuple[str, str | None]] = []

        async def delete_file(self, file_token: str, file_type: str | None = None) -> None:
            self.deleted.append((file_token, file_type))

    drive = DriveWithDelete()
    runner = SyncTaskRunner(
        tombstone_service=tombstone_service,
        link_service=link_service,
    )
    task = SyncTaskItem(
        id="task-folder-delete",
        name="云端文件夹删除执行测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._process_pending_deletes(
        task=task,
        status=status,
        drive_service=drive,
    )

    assert drive.deleted == [("fld-to-delete", "folder")]
    assert await link_service.list_by_task(task.id) == []
    assert any(item.status == "deleted" for item in status.last_files)


@pytest.mark.asyncio
async def test_resolve_cloud_parent_persists_created_folder_links(tmp_path: Path) -> None:
    class DriveWithCreate(FakeDriveService):
        def __init__(self) -> None:
            super().__init__(DriveNode(token="root", name="root", type="folder"))
            self.created: list[tuple[str, str]] = []

        async def list_files(
            self,
            folder_token: str,
            page_token: str | None = None,
            page_size: int = 200,
        ) -> DriveFileList:
            return DriveFileList(files=[], has_more=False, next_page_token=None)

        async def create_folder(self, parent_token: str, name: str) -> str:
            token = f"{parent_token}-{name}"
            self.created.append((parent_token, name))
            return token

    link_service = FakeLinkService()
    runner = SyncTaskRunner(link_service=link_service)
    task = SyncTaskItem(
        id="task-parent-link",
        name="上传父目录映射测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    local_file = tmp_path / "A" / "B" / "doc.md"
    local_file.parent.mkdir(parents=True)
    local_file.write_text("# doc", encoding="utf-8")
    drive = DriveWithCreate()

    parent_token = await runner._resolve_cloud_parent(task, local_file, drive)

    assert parent_token == "root-token-A-B"
    assert drive.created == [("root-token", "A"), ("root-token-A", "B")]
    links = await link_service.list_by_task(task.id)
    assert [(Path(item.local_path).name, item.cloud_token, item.cloud_type) for item in links] == [
        ("A", "root-token-A", "folder"),
        ("B", "root-token-A-B", "folder"),
    ]


@pytest.mark.asyncio
async def test_upload_file_skips_when_hash_unchanged(tmp_path: Path) -> None:
    class UploadingFileUploader:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def upload_file(self, file_path: Path, parent_node: str, parent_type: str = "explorer"):
            self.calls.append(str(file_path))
            return type("Result", (), {"file_token": "file-token", "file_hash": "hash"})()

    file_path = tmp_path / "keep.txt"
    file_path.write_text("same-content", encoding="utf-8")
    from src.services.file_hash import calculate_file_hash as _calc

    file_hash = _calc(file_path)
    link = SyncLinkItem(
        local_path=str(file_path),
        cloud_token="file-1",
        cloud_type="file",
        task_id="task-hash",
        updated_at=10.0,
        local_hash=file_hash,
        local_size=file_path.stat().st_size,
        local_mtime=file_path.stat().st_mtime,
    )
    uploader = UploadingFileUploader()
    runner = SyncTaskRunner(link_service=FakeLinkService([link]))
    task = SyncTaskItem(
        id="task-hash",
        name="hash",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._upload_file(task, status, file_path, uploader)  # type: ignore[arg-type]

    assert status.skipped_files == 1
    assert uploader.calls == []


@pytest.mark.asyncio
async def test_process_pending_deletes_records_delete_failed_when_drive_delete_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    tombstone_service = FakeTombstoneService()
    await tombstone_service.create_or_refresh(
        task_id="task-del-fail",
        local_path=str(tmp_path / "gone.md"),
        cloud_token="doc-need-delete",
        cloud_type="docx",
        source="local",
        reason="test",
        expire_at=0.0,
    )
    runner = SyncTaskRunner(
        tombstone_service=tombstone_service,
        link_service=FakeLinkService([SyncLinkItem(
            str(tmp_path / "gone.md"), "doc-need-delete", "docx", "task-del-fail", 1, local_hash="old",
        )]),
    )
    task = SyncTaskItem(
        id="task-del-fail",
        name="删除失败测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._process_pending_deletes(
        task=task,
        status=status,
        drive_service=FakeDriveService(DriveNode(token="root", name="root", type="folder")),
    )

    assert any(item.status == "delete_failed" for item in status.last_files)
    assert len(tombstone_service.pending) == 1
    assert tombstone_service.pending[0]["status"] == "failed"
    assert tombstone_service.pending[0]["expire_at"] > time.time()


class ConfirmedDeleteDocs(FakeDocxService):
    async def read_revision(self, document_id):
        assert document_id in {"doc-to-delete", "doc-main-token", "doc-deleted"}
        return 7


@pytest.mark.asyncio
async def test_process_pending_deletes_passes_cloud_type_to_drive_delete(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    tombstone_service = FakeTombstoneService()
    await tombstone_service.create_or_refresh(
        task_id="task-del-ok",
        local_path=str(tmp_path / "gone.md"),
        cloud_token="doc-to-delete",
        cloud_type="docx",
        source="local",
        reason="test",
        expire_at=0.0,
    )

    class DriveWithDelete(FakeDriveService):
        async def list_files(self, folder_token, **kwargs):
            return DriveFileList(files=[DriveFile(token="doc-to-delete",type="docx",name="gone",modified_time="100")])

        def __init__(self) -> None:
            super().__init__(DriveNode(token="root", name="root", type="folder"))
            self.deleted: list[tuple[str, str | None]] = []

        async def delete_file(self, file_token: str, file_type: str | None = None) -> None:
            self.deleted.append((file_token, file_type))

    drive = DriveWithDelete()
    runner = SyncTaskRunner(
        docx_service=ConfirmedDeleteDocs(),
        tombstone_service=tombstone_service,
        link_service=FakeLinkService([SyncLinkItem(
            str(tmp_path / "gone.md"), "doc-to-delete", "docx", "task-del-ok", 1, local_hash="old",
            cloud_revision="baseline|r=7", cloud_mtime=100,
        )]),
    )
    task = SyncTaskItem(
        id="task-del-ok",
        name="删除成功测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._process_pending_deletes(
        task=task,
        status=status,
        drive_service=drive,
    )

    assert drive.deleted == [("doc-to-delete", "docx")]
    assert any(item.status == "deleted" for item in status.last_files)
    assert not any(item.status == "delete_failed" for item in status.last_files)


@pytest.mark.asyncio
async def test_process_pending_deletes_cancels_cloud_delete_when_token_has_active_link(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    old_path = tmp_path / "old.md"
    new_path = tmp_path / "folder" / "old.md"
    new_path.parent.mkdir()
    new_path.write_text("# moved", encoding="utf-8")

    tombstone_service = FakeTombstoneService()
    await tombstone_service.create_or_refresh(
        task_id="task-del-guard",
        local_path=str(old_path),
        cloud_token="doc-shared",
        cloud_type="docx",
        source="local",
        reason="监听到本地删除事件",
        expire_at=0.0,
    )

    class DriveWithDelete(FakeDriveService):
        def __init__(self) -> None:
            super().__init__(DriveNode(token="root", name="root", type="folder"))
            self.deleted: list[tuple[str, str | None]] = []

        async def delete_file(self, file_token: str, file_type: str | None = None) -> None:
            self.deleted.append((file_token, file_type))

    drive = DriveWithDelete()
    runner = SyncTaskRunner(
        tombstone_service=tombstone_service,
        link_service=FakeLinkService(
            [
                SyncLinkItem(
                    local_path=str(old_path),
                    cloud_token="doc-shared",
                    cloud_type="docx",
                    task_id="task-del-guard",
                    updated_at=10.0,
                ),
                SyncLinkItem(
                    local_path=str(new_path),
                    cloud_token="doc-shared",
                    cloud_type="docx",
                    task_id="task-del-guard",
                    updated_at=20.0,
                ),
            ]
        ),
    )
    task = SyncTaskItem(
        id="task-del-guard",
        name="删除保护测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._process_pending_deletes(
        task=task,
        status=status,
        drive_service=drive,
    )

    assert drive.deleted == []
    assert tombstone_service.pending == []
    assert tombstone_service.marked[-1][1] == "cancelled"
    assert tombstone_service.marked[-1][2] == "云端文件仍绑定到其他本地路径"
    assert any(item.status == "identity_review" for item in status.last_files)
    assert status.failed_files == 0 and status.protected_files == 1
    assert not any(item.status == "deleted" for item in status.last_files)


def test_move_to_local_trash_silences_source_and_trash_target(tmp_path: Path) -> None:
    root = tmp_path / "sync-root"
    local_path = root / "old.md"
    local_path.parent.mkdir(parents=True)
    local_path.write_text("# old", encoding="utf-8")
    watcher = FakeWatcher()
    runner = SyncTaskRunner()
    task = SyncTaskItem(
        id="task-trash",
        name="回收目录测试",
        local_path=root.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    runner._watchers[task.id] = watcher  # type: ignore[assignment]

    moved_to = runner._move_to_local_trash(task, local_path)

    assert not local_path.exists()
    assert moved_to.exists()
    assert str(local_path) in {path for path, _ in watcher.silenced}
    assert str(moved_to) in {path for path, _ in watcher.silenced}


@pytest.mark.asyncio
async def test_process_pending_deletes_retains_md_mirror_copy(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    tombstone_service = FakeTombstoneService()
    await tombstone_service.create_or_refresh(
        task_id="task-del-md-mirror",
        local_path=str(tmp_path / "doc.md"),
        cloud_token="doc-main-token",
        cloud_type="docx",
        source="local",
        reason="test",
        expire_at=0.0,
    )

    class DriveWithMirror(FakeDriveService):
        def __init__(self) -> None:
            super().__init__(DriveNode(token="root", name="root", type="folder"))
            self.deleted: list[tuple[str, str | None]] = []

        async def delete_file(self, file_token: str, file_type: str | None = None) -> None:
            self.deleted.append((file_token, file_type))

        async def list_files(
            self,
            folder_token: str,
            page_token: str | None = None,
            page_size: int = 200,
        ) -> DriveFileList:
            if folder_token == "root-token":
                return DriveFileList(
                    files=[
                        DriveFile(token="doc-main-token", name="doc", type="docx", modified_time="100"),
                        DriveFile(
                            token="mirror-root-token",
                            name="_LarkSync_MD_Mirror",
                            type="folder",
                        )
                    ],
                    has_more=False,
                    next_page_token=None,
                )
            if folder_token == "mirror-root-token":
                return DriveFileList(
                    files=[
                        DriveFile(
                            token="mirror-md-token",
                            name="doc.md",
                            type="file",
                        )
                    ],
                    has_more=False,
                    next_page_token=None,
                )
            return DriveFileList(files=[], has_more=False, next_page_token=None)

        async def create_folder(self, parent_token: str, name: str) -> str:
            return "unused"

    drive = DriveWithMirror()
    runner = SyncTaskRunner(
        docx_service=ConfirmedDeleteDocs(),
        tombstone_service=tombstone_service,
        link_service=FakeLinkService([SyncLinkItem(
            str(tmp_path / "doc.md"), "doc-main-token", "docx", "task-del-md-mirror", 1, local_hash="old",
            cloud_revision="baseline|r=7", cloud_mtime=100,
        )]),
    )
    task = SyncTaskItem(
        id="task-del-md-mirror",
        name="删除镜像测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._process_pending_deletes(
        task=task,
        status=status,
        drive_service=drive,
    )

    assert ("doc-main-token", "docx") in drive.deleted
    assert ("mirror-md-token", "file") not in drive.deleted
    assert any(item.status == "deleted" for item in status.last_files)
    assert not any(item.status == "delete_failed" for item in status.last_files)


@pytest.mark.asyncio
async def test_process_pending_deletes_handles_cloud_already_deleted_as_success(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LARKSYNC_CONFIG", str(config_path))
    ConfigManager.reset()

    tombstone_service = FakeTombstoneService()
    await tombstone_service.create_or_refresh(
        task_id="task-del-idem",
        local_path=str(tmp_path / "gone.md"),
        cloud_token="doc-deleted",
        cloud_type="docx",
        source="local",
        reason="test",
        expire_at=0.0,
    )

    class DriveAlreadyDeleted(FakeDriveService):
        async def list_files(self, folder_token, **kwargs):
            return DriveFileList(files=[DriveFile(token="doc-deleted", name="gone", type="docx", modified_time="100")])

        def __init__(self) -> None:
            super().__init__(DriveNode(token="root", name="root", type="folder"))

        async def delete_file(self, file_token: str, file_type: str | None = None) -> None:
            raise RuntimeError(
                f"删除文件失败: file has been delete. token={file_token} type={file_type}"
            )

    runner = SyncTaskRunner(
        docx_service=ConfirmedDeleteDocs(),
        tombstone_service=tombstone_service,
        link_service=FakeLinkService([SyncLinkItem(
            str(tmp_path / "gone.md"), "doc-deleted", "docx", "task-del-idem", 1, local_hash="old",
            cloud_revision="baseline|r=7", cloud_mtime=100,
        )]),
    )
    task = SyncTaskItem(
        id="task-del-idem",
        name="删除幂等测试",
        local_path=tmp_path.as_posix(),
        cloud_folder_token="root-token",
        cloud_folder_name=None,
        base_path=None,
        sync_mode="bidirectional",
        update_mode="auto",
        enabled=True,
        created_at=0,
        updated_at=0,
    )
    status = runner.get_status(task.id)

    await runner._process_pending_deletes(
        task=task,
        status=status,
        drive_service=DriveAlreadyDeleted(),
    )

    assert any(item.status == "deleted" for item in status.last_files)
    assert not any(item.status == "delete_failed" for item in status.last_files)
    assert tombstone_service.pending == []


def test_should_skip_download_for_unchanged_respects_local_hash(tmp_path: Path) -> None:
    local_path = tmp_path / "report.pdf"
    local_path.write_text("v1", encoding="utf-8")
    from src.services.file_hash import calculate_file_hash as _calc

    same_hash = _calc(local_path)
    persisted_same = SyncLinkItem(
        local_path=str(local_path),
        cloud_token="file-1",
        cloud_type="file",
        task_id="task-a",
        updated_at=100.0,
        local_hash=same_hash,
        cloud_mtime=100.0,
    )
    assert (
        SyncTaskRunner._should_skip_download_for_unchanged(
            local_path=local_path,
            cloud_mtime=100.0,
            persisted=persisted_same,
            effective_token="file-1",
            effective_type="file",
        )
        is True
    )

    persisted_diff = SyncLinkItem(
        local_path=str(local_path),
        cloud_token="file-1",
        cloud_type="file",
        task_id="task-a",
        updated_at=100.0,
        local_hash="another-hash",
        cloud_mtime=100.0,
    )
    assert (
        SyncTaskRunner._should_skip_download_for_unchanged(
            local_path=local_path,
            cloud_mtime=100.0,
            persisted=persisted_diff,
            effective_token="file-1",
            effective_type="file",
        )
        is False
    )
