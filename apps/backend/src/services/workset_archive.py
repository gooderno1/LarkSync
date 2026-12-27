"""Local content-addressed pins. The manifest is the only publication point."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.services.file_workspace import FileWorkspace, WorkspaceError, checked_path
from src.services.legacy_documents import copy_verified
from src.services.reference_graph import (
    OK,
    Member,
    Reference,
    WorksetReport,
    allowed_path,
    canonical,
)
from src.services.transfer_guard import fingerprint, signature

Mode = Literal["file", "workset"]
ID = re.compile(r"[0-9a-f]{64}")


class PinManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal[1] = 1
    scope: str
    entry: str
    mode: Mode
    members: list[Member] = Field(min_length=1)
    references: list[Reference]


class PinEntry(BaseModel):
    id: str
    entry: str
    mode: Mode
    created_at: float
    files: int
    links: int
    pdf_pages: int
    total_bytes: int
    damaged: bool = False
    repaired: int = 0


class Recovery(BaseModel):
    directory: str
    entry: str
    verified: int
    references: int


def _sync_directory(folder: Path):
    if os.name == "posix":
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _validate(manifest: PinManifest):
    paths = {m.path for m in manifest.members}
    if manifest.members[0].path != manifest.entry or len(paths) != len(manifest.members):
        raise WorkspaceError("归档清单存在重复路径或主文件不一致")
    if manifest.mode == "file" and (len(paths) != 1 or manifest.references):
        raise WorkspaceError("单文件清单异常")
    for ref in manifest.references:
        if (
            ref.source not in paths
            or ref.status not in OK
            or (ref.status == "local" and ref.target not in paths)
        ):
            raise WorkspaceError("工作集引用未闭合，已停止恢复")


class PinStore:
    def __init__(self, ws: FileWorkspace):
        self.ws = ws
        self.scope = hashlib.sha256(canonical([ws.task.account_id, ws.task.id, str(ws.root)])).hexdigest()

    def storage(self) -> Path:
        base = self.ws.protected_storage()
        checked_path(base, "pins/.probe")
        return base / "pins"

    def _manifest(self, identifier: str) -> Path:
        if not ID.fullmatch(identifier):
            raise WorkspaceError("固定版本标识不合法")
        return checked_path(self.storage(), "manifests/" + identifier + ".json")

    def _object(self, sha256: str) -> Path:
        if not ID.fullmatch(sha256):
            raise WorkspaceError("内容摘要不合法")
        return checked_path(self.storage(), "objects/" + sha256[:2] + "/" + sha256)

    def _read(self, identifier: str) -> PinManifest:
        path = self._manifest(identifier)
        try:
            if path.stat().st_size > 128 * 1024 * 1024:
                raise WorkspaceError("归档清单过大")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != identifier:
                raise WorkspaceError("归档清单已损坏，未恢复")
            manifest = PinManifest.model_validate_json(data)
        except (OSError, ValidationError) as exc:
            raise WorkspaceError("未找到完整的固定版本清单") from exc
        if manifest.scope != self.scope:
            raise WorkspaceError("该归档不属于当前任务")
        _validate(manifest)
        return manifest

    def describe(self, identifier: str) -> PinEntry:
        m = self._read(identifier)
        return PinEntry(
            id=identifier,
            entry=m.entry,
            mode=m.mode,
            created_at=self._manifest(identifier).stat().st_mtime,
            files=len(m.members),
            links=len(m.references),
            pdf_pages=sum(r.page is not None for r in m.references),
            total_bytes=sum(v.size for v in m.members),
        )

    def listing(self) -> list[PinEntry]:
        root = checked_path(self.storage(), "manifests/.probe").parent
        result = []
        for file in root.glob("*.json"):
            if not ID.fullmatch(file.stem):
                continue
            try:
                result.append(self.describe(file.stem))
            except (WorkspaceError, OSError):
                result.append(
                    PinEntry(
                        id=file.stem,
                        entry="清单损坏，暂不可恢复",
                        mode="file",
                        created_at=0,
                        files=0,
                        links=0,
                        pdf_pages=0,
                        total_bytes=0,
                        damaged=True,
                    )
                )
        return sorted(result, key=lambda row: -row.created_at)

    def prepare(self, report: WorksetReport, mode: Mode) -> PinManifest:
        if mode == "workset" and not report.complete:
            raise WorkspaceError("有未解决的本地引用，无法固定完整工作集。可以先单独固定原文。")
        manifest = PinManifest(
            scope=self.scope,
            entry=report.entry,
            mode=mode,
            members=report.members if mode == "workset" else report.members[:1],
            references=report.references if mode == "workset" else [],
        )
        _validate(manifest)
        return manifest

    def publish(self, manifest: PinManifest) -> PinEntry:
        payload = canonical(manifest.model_dump())
        if len(payload) > 128 * 1024 * 1024:
            raise WorkspaceError("归档清单超过单次存储上限，请拆分工作集")
        identifier = hashlib.sha256(payload).hexdigest()
        target = self._manifest(identifier)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".pin-", dir=self.storage()) as tmp:
            staged = Path(tmp)
            objects = {}
            for member in manifest.members:
                file = allowed_path(self.ws, member.path)
                dest = self._object(member.sha256)
                if member.sha256 in objects:
                    continue
                objects[member.sha256] = dest
                if dest.exists():
                    if fingerprint(dest) != member.sha256:
                        raise WorkspaceError("历史内容校验失败，保留原有固定版本")
                else:
                    copy_verified(file, staged / member.sha256, member.sha256)
            # The second pass also checks every duplicate occurrence, including
            # two same-size files with the same name in different directories.
            for member in manifest.members:
                file = allowed_path(self.ws, member.path)
                if fingerprint(file) != member.sha256 or file.stat().st_mtime_ns != member.modified_ns:
                    raise WorkspaceError("固定期间内容有变化，请重新核对工作集")
            existing = self.describe(identifier) if target.exists() else None
            with (staged / "manifest").open("xb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            for digest, dest in objects.items():
                self._object(digest)
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(staged / digest, dest)
                    _sync_directory(dest.parent)
                    if existing:
                        existing.repaired += 1
                if fingerprint(dest) != digest:
                    raise WorkspaceError("固定内容校验不一致，归档未发布")
            self._manifest(identifier)
            if existing:
                self._read(identifier)
                return existing
            os.rename(staged / "manifest", target)
            _sync_directory(target.parent)
        return self.describe(identifier)

    def restore(self, identifier: str) -> Recovery:
        manifest = self._read(identifier)
        folder = checked_path(self.storage(), "recovered/.probe").parent
        folder.mkdir(parents=True, exist_ok=True)
        destination = folder / ("restore-" + uuid.uuid4().hex[:16])
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=self.storage()) as tmp:
            stage = Path(tmp) / "files"
            stage.mkdir()
            for member in manifest.members:
                source = self._object(member.sha256)
                if not source.is_file() or source.stat().st_size != member.size:
                    raise WorkspaceError("归档内容缺失或大小不符，未恢复")
                target = checked_path(stage, member.path)
                copy_verified(source, target, member.sha256)
                os.utime(target, ns=(member.modified_ns, member.modified_ns))
            for member in manifest.members:
                if signature(checked_path(stage, member.path))[:2] != (member.sha256, member.size):
                    raise WorkspaceError("恢复后校验失败，未输出工作集")
            if self._read(identifier) != manifest:
                raise WorkspaceError("恢复期间清单已变化")
            checked_path(self.storage(), "recovered/.probe")
            if destination.exists() or destination.is_symlink():
                raise WorkspaceError("恢复路径已占用")
            os.rename(stage, destination)
            _sync_directory(folder)
        return Recovery(
            directory=str(destination),
            entry=manifest.entry,
            verified=len(manifest.members),
            references=len(manifest.references),
        )
