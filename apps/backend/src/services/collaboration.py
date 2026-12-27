"""Explicit Markdown collaboration. One local path has exactly one writable peer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from src.services.docx_revision import parse_revision, read_revision, stamp_revision
from src.services.docx_service import DocxService
from src.services.drive_service import DriveService
from src.services.file_downloader import FileDownloader
from src.services.file_versions import compare_files
from src.services.file_workspace import (
    BoundFile,
    FileWorkspace,
    WorkspaceError,
    checked_path,
    cloud_children,
)
from src.services.import_task_service import ImportTaskError, ImportTaskService
from src.services.legacy_documents import install_projection, resource_manifest
from src.services.markdown_identity import direction_allowed, key, natural_path
from src.services.sync_link_service import SyncLinkItem, stream_task_links
from src.services.sync_path_mode import allows_resource_download, resource_scope
from src.services.transcoder import DocxTranscoder
from src.services.transfer_guard import fingerprint, keep_version, signature

Action = Literal["create", "switch", "undo", "resume", "detach", "cancel", "recover"]


class CollaborationReport(BaseModel):
    state: Literal["new", "independent", "online", "creating", "undoing", "detached"]
    partner: str
    origin_hash: str
    proof: str
    warnings: list[str] = Field(default_factory=list)
    can_switch: bool = False
    can_undo: bool = False
    can_detach: bool = False
    can_recover: bool = False
    diff: str | None = None
    different: bool = False
    truncated: bool = False


def _digest(*values) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _markdown(path: Path, expected: str) -> str:
    with path.open("rb") as stream:
        data = stream.read(20 * 1024 * 1024 + 1)
    if len(data) > 20 * 1024 * 1024:
        raise WorkspaceError("Markdown 超过导入限制，请继续使用原文件同步")
    if hashlib.sha256(data).hexdigest() != expected:
        raise WorkspaceError("文件在读取时已改变，请重新核对")
    try:
        content = data.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeError:
        raise WorkspaceError("只支持 UTF-8 Markdown，原文件同步不受影响") from None
    if not content.strip() or "\0" in content:
        raise WorkspaceError("内容为空或格式不支持，未转换")
    return content


def _risks(content: str) -> list[str]:
    warnings = []
    if re.search(
        r"!\[|\[\[|<(?:[a-z][a-z0-9+.-]*:|[^\s<>]+@)|<\s*(?:img|video|audio|source|object|iframe|embed|a)\b|\]\s*[\[(]|^\s*\[[^\]]+\]:",
        content,
        re.I | re.M,
    ):
        warnings.append("包含图片、附件或链接。导入不能证明目标可访问或页码有效，只能建立独立副本。")
    return warnings


def _write_receipt(path: Path, receipt: dict, *, first: bool = False):
    # Never retry a request whose response could have been lost.
    target = path if first else path.with_suffix(".tmp")
    with target.open("x" if first else "w", encoding="utf-8") as stream:
        json.dump(receipt, stream)
        stream.flush()
        os.fsync(stream.fileno())
    if not first:
        os.replace(target, path)


def _confirm(report: CollaborationReport, proof: str | None):
    if report.proof != proof:
        raise WorkspaceError("本地或飞书状态已变化，请重新核对后确认")


class Collaboration:
    def __init__(
        self,
        workspace: FileWorkspace,
        drive: DriveService,
        docs: DocxService,
        transcoder: DocxTranscoder,
        files: FileDownloader,
        imports: ImportTaskService,
    ):
        self.ws = workspace
        self.drive = drive
        self.docs = docs
        self.transcoder = transcoder
        self.files = files
        self.imports = imports

    def _check(self, bound: BoundFile):
        link = bound.link
        if bound.path.suffix.lower() != ".md" or link.review_pending or link.via_shortcut:
            raise WorkspaceError("仅支持已核对的 Markdown 直接映射")
        if not all(
            direction_allowed(self.ws.task, replace(link, pair_role=None), d) for d in ("upload", "download")
        ):
            raise WorkspaceError("原件和副本需同时允许双向同步")
        self.ws.protected_storage(bound)

    async def _raw(self, bound: BoundFile) -> tuple[str, str]:
        link = bound.link
        if link.cloud_type != "file" or not link.local_hash:
            raise WorkspaceError("请先同步原始 Markdown 文件")
        parent, member = await self.ws.member(self.drive, bound)
        if not member.name.lower().endswith(".md") or not await self.files.matches_file(
            link.cloud_token, expected_hash=link.local_hash, expected_size=link.local_size
        ):
            raise WorkspaceError("飞书原件和已确认版本不一致，请先同步")
        return parent, member.name

    async def _pair(self, bound: BoundFile) -> BoundFile:
        link = bound.link
        if not link.pair_path or not link.origin_hash:
            raise WorkspaceError("找不到协作关系，请重新选择原路径")
        peer = await self.ws.links.get_by_local_path(link.pair_path)
        row = self.ws.row(peer) if peer else None
        if (
            not peer
            or not row
            or peer.pair_path != str(bound.path)
            or peer.origin_hash != link.origin_hash
            or Path(peer.local_path).parent != bound.path.parent
            or peer.cloud_token == link.cloud_token
            or {link.cloud_type, peer.cloud_type} != {"docx", "file"}
            or (link.pair_role, peer.pair_role)
            not in {
                ("source", "copy"),
                ("active", "retained"),
                ("creating", "receiving"),
                ("undo_active", "undo_retained"),
            }
        ):
            raise WorkspaceError("请从原路径操作。协作关系不完整时不能切换")
        partner = await self.ws.resolve(row.path, row.binding)
        self._check(partner)
        return partner

    async def inspect(
        self, bound: BoundFile, *, action: Action | None = None, proof: str | None = None
    ) -> CollaborationReport:
        bound = await self.ws.resolve(bound.relative, bound.binding)
        self._check(bound)
        if bound.link.pair_role is None:
            return await self._new(bound, action, proof)
        partner = await self._pair(bound)
        if bound.link.pair_role in {"creating", "undo_active"}:
            creating = bound.link.pair_role == "creating"
            report = CollaborationReport(
                state="creating" if creating else "undoing",
                can_detach=creating,
                partner=partner.relative,
                origin_hash=bound.link.origin_hash,
                proof=_digest(bound.binding, partner.binding, bound.link.local_hash, partner.link.local_hash),
                warnings=["上次操作未完成，双方已暂停自动写入。继续时只使用已核对的文件。"],
            )
            if action is None:
                return report
            _confirm(report, proof)
            if action == "detach" and creating:
                return await self._detach(bound, partner, report, unverified=True)
            if action == "cancel" and not creating:
                return await self._cancel_undo(bound, partner, report)
            if action != "resume":
                raise WorkspaceError("请先完成上次操作")
            if creating:
                await self._materialize(bound, partner)
            else:
                await self._finish_undo(bound, partner)
            return await self._refresh(bound)
        if bound.link.pair_role == "active" and not partner.path.exists():
            digest = partner.link.origin_hash
            saved = self.ws.protected_storage(partner) / digest
            if fingerprint(saved) != digest:
                saved = self.ws.protected_storage(bound) / digest
            available = fingerprint(saved) == digest
            report = CollaborationReport(
                state="online",
                partner=partner.relative,
                origin_hash=digest,
                can_recover=available,
                proof=_digest(bound.binding, partner.binding, digest, "missing-retained"),
                warnings=[
                    "本机保留原件缺失，可从已核对的本机历史恢复。"
                    if available
                    else "本机保留原件缺失，保护副本不可用。请在副本路径的版本历史中另存转换来源版本，核对摘要后放回副本路径。"
                ],
            )
            if action is None:
                return report
            _confirm(report, proof)
            if action != "recover" or not available:
                raise WorkspaceError("暂时无法恢复缺失原件")
            checked_path(self.ws.root, partner.relative)
            await asyncio.to_thread(
                install_projection,
                self.ws.task.id,
                partner.path,
                saved,
                {},
                None,
                digest,
                partner.link.local_mtime or time.time(),
            )
            return await self._refresh(bound)
        if bound.link.pair_role == "source" and not partner.path.exists():
            report = CollaborationReport(
                state="independent",
                partner=partner.relative,
                origin_hash=bound.link.origin_hash,
                can_detach=True,
                proof=_digest(bound.binding, partner.binding, fingerprint(bound.path), "missing"),
                warnings=["副本缺失，已阻止联动删除。可以先同步找回，或解除关联后单独核对。"],
            )
            if action is None:
                return report
            _confirm(report, proof)
            if action == "detach":
                return await self._detach(bound, partner, report, unverified=True)
            raise WorkspaceError("请先检查缺失的协作副本")
        return await self._existing(bound, partner, action, proof)

    async def _detach(
        self, main: BoundFile, peer: BoundFile, report: CollaborationReport, *, unverified: bool
    ):
        if not report.can_detach or main.link.pair_role not in {"creating", "source"}:
            raise WorkspaceError("请先撤回切换")
        if fingerprint(main.path) is None:
            raise WorkspaceError("原件缺失，请先核对原文件")
        await self.ws.links.commit_pair(
            (main.link, peer.link),
            (
                replace(main.link, pair_path=None, pair_role=None, origin_hash=None),
                replace(peer.link, pair_path=None, pair_role=None, review_pending=unverified),
            ),
        )
        report.state = "detached"
        report.can_switch = report.can_detach = False
        return report

    async def _cancel_undo(self, main: BoundFile, peer: BoundFile, report: CollaborationReport):
        # Recover the *previous* local baseline only. Never acknowledge subsequent
        # cloud changes or overwrite bytes outside the interrupted operation.
        for target, other in ((main, peer), (peer, main)):
            before = fingerprint(target.path)
            if before == target.link.local_hash:
                continue
            saved = self.ws.protected_storage(target) / target.link.local_hash
            if before != other.link.local_hash or fingerprint(saved) != target.link.local_hash:
                raise WorkspaceError("恢复过程中出现新修改，保留双方并暂停自动写入")
            await asyncio.to_thread(
                install_projection,
                self.ws.task.id,
                target.path,
                saved,
                {},
                before,
                target.link.local_hash,
                target.link.local_mtime or time.time(),
            )
        if any(fingerprint(v.path) != v.link.local_hash for v in (main, peer)):
            raise WorkspaceError("本地内容已变化，保留保护状态")
        await self.ws.links.commit_pair(
            (main.link, peer.link),
            (replace(main.link, pair_role="active"), replace(peer.link, pair_role="retained")),
        )
        report.state = "online"
        report.warnings = ["撤回已取消。已恢复切换前的本地基线，飞书后续修改需重新同步。"]
        return report

    async def _refresh(self, bound: BoundFile) -> CollaborationReport:
        link = await self.ws.links.get_by_local_path(str(bound.path))
        row = self.ws.row(link) if link else None
        if not row:
            raise WorkspaceError("文件关系已变化，请刷新列表")
        return await self.inspect(await self.ws.resolve(row.path, row.binding))

    async def _new(self, bound: BoundFile, action: Action | None, proof: str | None) -> CollaborationReport:
        raw = bound.link
        parent, raw_name = await self._raw(bound)
        digest = raw.local_hash
        content = await asyncio.to_thread(_markdown, bound.path, digest)
        dest = bound.path.with_name(bound.path.stem + "（副本）.md")
        relative = dest.relative_to(self.ws.root).as_posix()
        checked_path(self.ws.root, relative)
        prospective = SyncLinkItem(
            str(dest),
            "pending",
            "docx",
            self.ws.task.id,
            time.time(),
            account_id=raw.account_id,
            cloud_name=dest.stem,
            cloud_parent_token=parent,
        )
        if not self.ws.row(prospective):
            raise WorkspaceError("协作稿路径已被忽略")
        self._check(BoundFile(dest, relative, "", prospective))
        if dest.exists() or await self.ws.links.get_by_local_path(str(dest)):
            raise WorkspaceError("副本路径已使用，请先处理同名文件，不会覆盖")
        storage = self.ws.protected_storage(bound)
        marker = storage / (".import-" + bound.binding + ".json")
        report = CollaborationReport(
            state="new",
            partner=relative,
            origin_hash=digest,
            proof=_digest(bound.binding, digest, relative, parent, raw_name),
            warnings=_risks(content),
        )
        job = None
        if marker.exists():
            data = json.loads(marker.read_text(encoding="utf-8"))
            if data.get("proof") != report.proof or not data.get("ticket"):
                raise WorkspaceError("上次导入结果待确认，请先检查飞书目录，不重复创建")
            job = data["ticket"]
            report.warnings.append("存在待核验的飞书导入任务，继续将读取上次结果，不会再次导入。")
        elif any(
            key(natural_path(dest, x.type, x.name)) == key(dest)
            for x in await cloud_children(self.drive, parent)
        ):
            raise WorkspaceError("飞书已有同名对象，未创建副本")
        if action is None:
            return report
        if action != "create":
            raise WorkspaceError("请先创建独立协作副本")
        _confirm(report, proof)
        await asyncio.to_thread(keep_version, self.ws.task.id, bound.path, bound.path, digest)
        if not job:

            async def validate_submission():
                latest = await self.ws.resolve(bound.relative, bound.binding)
                self._check(latest)
                self._check(BoundFile(dest, relative, "", prospective))
                if latest.link != raw or await self._raw(latest) != (parent, raw_name):
                    raise WorkspaceError("导入前源文件已改变")
                checked_path(self.ws.root, relative)
                if (
                    fingerprint(bound.path) != digest
                    or dest.exists()
                    or await self.ws.links.get_by_local_path(str(dest))
                    or any(
                        key(natural_path(dest, x.type, x.name)) == key(dest)
                        for x in await cloud_children(self.drive, parent)
                    )
                ):
                    raise WorkspaceError("原件或副本路径已变化，未重新提交")

            await validate_submission()
            _write_receipt(marker, {"proof": report.proof}, first=True)
            request = await self.imports.create_import_task(
                file_token=raw.cloud_token,
                mount_key=parent,
                file_extension="md",
                file_name=dest.stem,
                before_retry=validate_submission,
            )
            job = request.ticket
            _write_receipt(marker, {"proof": report.proof, "ticket": job})
        try:
            token = await self.imports.wait_for_result(job)
        except ImportTaskError:
            raise WorkspaceError("导入未确认或存在截断、资源缺失警告。请在飞书核对，原关系未变。") from None
        if (
            not token
            or token == raw.cloud_token
            or any([l.cloud_token == token async for l in stream_task_links(self.ws.links, raw.task_id)])
        ):
            raise WorkspaceError("导入回执无法确认新文档身份，已保留原件")
        doc = replace(prospective, cloud_token=token)
        new = BoundFile(dest, relative, "", doc)
        _, member = await self.ws.member(self.drive, new)
        if not member.modified_time or not member.modified_time.isdecimal():
            raise WorkspaceError("未取得协作稿更新时间，未确认转换")
        mtime = float(member.modified_time)
        while mtime >= 1e11:
            mtime /= 1000
        if mtime <= 0:
            raise WorkspaceError("协作稿更新时间无效")
        with tempfile.TemporaryDirectory(prefix="larksync-collab-") as folder:
            staged = Path(folder) / dest.name
            rev = await self._project(new, staged)
            text = await asyncio.to_thread(_markdown, staged, fingerprint(staged))
            resources = await asyncio.to_thread(resource_manifest, staged.parent, staged)
            for rel, expected in resources.items():
                resource = checked_path(dest.parent, rel)
                if fingerprint(resource) not in (None, expected):
                    raise WorkspaceError("本机已有不同内容的同名资源，原件继续独立同步")
                if not allows_resource_download(resource, self.ws.task):
                    raise WorkspaceError("副本包含禁止下载的资源，未更改原件")
            # Preserve BOM and line endings when the full document round-trips.
            if not resources and text.removesuffix("\n") == content.removesuffix("\n"):
                staged.write_bytes((storage / digest).read_bytes())
                if fingerprint(staged) != digest:
                    raise WorkspaceError("原件保护副本核验失败")
            projected, size, _ = signature(staged)
            saved = self.ws.protected_storage(new) / "collaboration"
            saved.mkdir(parents=True, exist_ok=True)
            self._cache(staged, saved, projected, resources)
            await self._raw(bound)
            if (
                fingerprint(bound.path) != digest
                or dest.exists()
                or await read_revision(self.docs, token) != rev
            ):
                raise WorkspaceError("导入期间原件或协作稿已变化，请先核对")
            from src.services.sync_runner import SyncTaskRunner

            revision = stamp_revision(SyncTaskRunner._build_cloud_revision(token, mtime), rev)
            starting = replace(
                raw,
                pair_role="creating",
                pair_path=str(dest),
                origin_hash=digest,
                cloud_name=raw_name,
                cloud_parent_token=parent,
            )
            receiving = replace(
                doc,
                pair_role="receiving",
                pair_path=str(bound.path),
                origin_hash=digest,
                local_hash=projected,
                local_size=size,
                cloud_mtime=mtime,
                cloud_revision=revision,
            )
            await self.ws.links.commit_pair((raw, None), (starting, receiving))
        await self._materialize(replace(bound, link=starting), replace(new, link=receiving))
        return await self._refresh(bound)

    async def _project(self, bound: BoundFile, staged: Path) -> int:
        token = bound.link.cloud_token
        rev = await read_revision(self.docs, token)
        if not rev:
            raise WorkspaceError("协作稿缺少修订号")
        blocks = await self.docs.list_blocks(token)
        with self.ws.project_resources(staged.parent, bound.path.parent):
            text = await self.transcoder.to_markdown(token, blocks, base_dir=staged.parent, link_map={})
        if not text.strip() or await read_revision(self.docs, token) != rev:
            raise WorkspaceError("协作稿为空或在转换期间已改变，未确认")
        with staged.open("xb") as out:
            out.write(text.encode("utf-8"))
        return rev

    @staticmethod
    def _cache(staged: Path, saved: Path, digest: str, resources: dict[str, str]):
        import shutil

        target = saved / digest
        with tempfile.TemporaryDirectory(dir=saved) as root:
            copy = Path(root) / "files"
            shutil.copytree(staged.parent, copy)
            _write_receipt(Path(root) / "resources.json", resources, first=True)
            if not target.exists():
                target.mkdir()
            for name in ("files", "resources.json"):
                if not (target / name).exists():
                    (Path(root) / name).rename(target / name)
        if (
            fingerprint(target / "files" / staged.name) != digest
            or resource_manifest(target / "files", target / "files" / staged.name) != resources
            or json.loads((target / "resources.json").read_text(encoding="utf-8")) != resources
        ):
            raise WorkspaceError("协作稿保护副本校验失败")

    async def _materialize(self, main: BoundFile, peer: BoundFile):
        from src.services.sync_runner import SyncTaskRunner

        doc = peer.link
        cache = self.ws.protected_storage(peer) / "collaboration" / doc.local_hash
        resources = json.loads((cache / "resources.json").read_text(encoding="utf-8"))
        files = cache / "files"
        staged = checked_path(files, peer.path.name)
        if fingerprint(staged) != doc.local_hash or resource_manifest(files, staged) != resources:
            raise WorkspaceError("核验副本不完整，未更改原件")
        for rel in resources:
            if not allows_resource_download(checked_path(peer.path.parent, rel), self.ws.task):
                raise WorkspaceError("当前规则不允许下载副本资源")
        await self._verify_cloud(main, peer)
        before = fingerprint(peer.path)
        if before not in (None, doc.local_hash):
            raise WorkspaceError("待写入位置出现其他文件，保留现场")
        _, _, modified = await asyncio.to_thread(
            install_projection,
            self.ws.task.id,
            peer.path,
            staged,
            resources,
            before,
            doc.local_hash,
            doc.cloud_mtime,
        )
        text = _markdown(peer.path, doc.local_hash)
        with resource_scope(self.ws.task):
            resource_signature = await asyncio.to_thread(
                SyncTaskRunner._calculate_local_resource_signature, text, peer.path.parent
            )
        await self._verify_cloud(main, peer)
        if fingerprint(peer.path) != doc.local_hash:
            raise WorkspaceError("协作稿在写入期间已改变，暂停自动同步")
        await self.ws.links.commit_pair(
            (main.link, doc),
            (
                replace(main.link, pair_role="source"),
                replace(
                    doc,
                    pair_role="copy",
                    local_mtime=modified,
                    local_resource_signature=resource_signature,
                    resource_sync_revision=doc.cloud_revision,
                ),
            ),
        )

    async def _existing(
        self, main: BoundFile, peer: BoundFile, action: Action | None, proof: str | None
    ) -> CollaborationReport:
        active = main.link.pair_role == "active"
        raw, online = (peer, main) if active else (main, peer)
        origin = raw.link.origin_hash
        current = await asyncio.to_thread(compare_files, main.path, peer.path)
        warnings = []
        if not current.current_hash:
            raise WorkspaceError("文件缺失，请检查本地目录")
        source = await asyncio.to_thread(
            _markdown, raw.path, current.selected_hash if active else current.current_hash
        )
        warnings.extend(_risks(source))
        await self._raw(raw)
        await self.ws.member(self.drive, online)
        rev = await read_revision(self.docs, online.link.cloud_token)
        title = "online" if active else "independent"
        ready = (
            bool(rev)
            and rev == parse_revision(online.link.cloud_revision)
            and current.current_hash == main.link.local_hash
            and current.selected_hash == peer.link.local_hash
        )
        if not ready:
            warnings.append("存在尚未同步的更改，请先完成同步。")
        same = current.current_hash == current.selected_hash == origin
        if not same:
            warnings.append("正文与转换来源不一致。请核对差异，双方继续独立保存。")
        report = CollaborationReport(
            state=title,
            partner=peer.relative,
            origin_hash=origin,
            proof=_digest(
                title, main.binding, peer.binding, current.current_hash, current.selected_hash, rev, origin
            ),
            warnings=warnings,
            diff=current.diff,
            truncated=current.truncated,
            different=current.current_hash != current.selected_hash,
            can_switch=not active
            and ready
            and same
            and not warnings
            and not online.link.local_resource_signature,
            can_undo=active and ready and raw.link.local_hash == origin,
            can_detach=not active,
        )
        if action is None:
            return report
        _confirm(report, proof)
        if action == "detach" and report.can_detach:
            return await self._detach(main, peer, report, unverified=not ready)
        if not ((action == "switch" and report.can_switch) or (action == "undo" and report.can_undo)):
            raise WorkspaceError("当前状态不允许切换或撤回，请重新核对")
        for item in (main, peer):
            await asyncio.to_thread(keep_version, self.ws.task.id, item.path, item.path, item.link.local_hash)
        # The server may have changed after preview. No cloud mutation during the switch.
        await self._raw(raw)
        await self.ws.member(self.drive, online)
        for item in (main, peer):
            checked_path(self.ws.root, item.relative)
            if fingerprint(item.path) != item.link.local_hash:
                raise WorkspaceError("切换期间本地文件已变化")
        if await read_revision(self.docs, online.link.cloud_token) != rev:
            raise WorkspaceError("切换期间协作内容已更新")
        if not active:
            with tempfile.TemporaryDirectory(prefix="larksync-verify-") as folder:
                path = Path(folder) / peer.path.name
                if (
                    await self._project(online, path) != rev
                    or resource_manifest(path.parent, path)
                    or _markdown(path, fingerprint(path)).removesuffix("\n") != source.removesuffix("\n")
                ):
                    raise WorkspaceError("最新投影或附件未通过核对，原件继续独立同步")
            await self._verify_cloud(raw, online)
            if fingerprint(main.path) != origin or fingerprint(peer.path) != origin:
                raise WorkspaceError("切换期间本地内容已改变")
            await self.ws.links.commit_pair(
                (main.link, peer.link),
                (
                    replace(
                        online.link,
                        local_path=str(main.path),
                        pair_path=str(peer.path),
                        pair_role="active",
                        local_mtime=main.path.stat().st_mtime,
                    ),
                    replace(
                        raw.link,
                        local_path=str(peer.path),
                        pair_path=str(main.path),
                        pair_role="retained",
                        local_mtime=peer.path.stat().st_mtime,
                    ),
                ),
            )
        else:
            first = replace(main.link, pair_role="undo_active")
            second = replace(peer.link, pair_role="undo_retained")
            await self.ws.links.commit_pair((main.link, peer.link), (first, second))
            await self._finish_undo(replace(main, link=first), replace(peer, link=second))
        return await self._refresh(main)

    async def _verify_cloud(self, raw: BoundFile, online: BoundFile) -> None:
        await self._raw(raw)
        await self.ws.member(self.drive, online)
        expected = parse_revision(online.link.cloud_revision)
        if not expected or await read_revision(self.docs, online.link.cloud_token) != expected:
            raise WorkspaceError("协作稿修订已变化，未解除保护")

    async def _finish_undo(self, main: BoundFile, peer: BoundFile):
        # Both mappings stay protected until BOTH files have verified bytes.
        online, raw = main.link, peer.link
        for dest, other in ((peer, main), (main, peer)):
            await self._verify_cloud(peer, main)
            checked_path(self.ws.root, dest.relative)
            source = self.ws.protected_storage(other) / other.link.local_hash
            before = fingerprint(dest.path)
            if before == other.link.local_hash:
                continue
            if before != dest.link.local_hash or fingerprint(source) != other.link.local_hash:
                raise WorkspaceError("撤回期间文件改变，请保留新内容并检查本地历史")
            await asyncio.to_thread(
                install_projection,
                self.ws.task.id,
                dest.path,
                source,
                {},
                before,
                other.link.local_hash,
                other.link.local_mtime or time.time(),
            )
        await self._verify_cloud(peer, main)
        if fingerprint(main.path) != raw.local_hash or fingerprint(peer.path) != online.local_hash:
            raise WorkspaceError("本地核验未完成，已保护双方文件")
        await self.ws.links.commit_pair(
            (online, raw),
            (
                replace(
                    raw,
                    local_path=str(main.path),
                    pair_path=str(peer.path),
                    pair_role="source",
                    local_mtime=main.path.stat().st_mtime,
                ),
                replace(
                    online,
                    local_path=str(peer.path),
                    pair_path=str(main.path),
                    pair_role="copy",
                    local_mtime=peer.path.stat().st_mtime,
                ),
            ),
        )
