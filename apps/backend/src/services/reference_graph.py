"""Resolve Markdown references only in the selected local task. Never follow a URL."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections import Counter, deque
from collections.abc import Callable
from functools import cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field

from src.core.sync_path_policy import (
    in_protected_history,
    is_hidden_or_cache_relative_path,
    is_temporary_local_name,
)
from src.services.file_workspace import (
    BoundFile,
    FileWorkspace,
    WorkspaceError,
    checked_path,
)
from src.services.markdown_identity import natural_path
from src.services.markdown_references import Destination, destinations, pdf_page
from src.services.sync_link_service import SyncLinkItem
from src.services.transfer_guard import signature

# Bounds are explicit. Oversize Markdown can still be preserved as a single file.
MAX_MARKDOWN = 32 * 1024 * 1024
MAX_FILES = 50000
MAX_REFERENCES = 100000
OK = {"local", "external", "anchor", "embedded"}
MARKDOWN = {".md", ".markdown", ".mark"}
_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")


class Member(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(ge=0)
    modified_ns: int
    baseline: Literal["confirmed", "changed", "unbound", "pending", "protected"]
    kind: str = ""
    binding: str = ""
    cloud: Literal["unknown", "same", "different", "revision", "unavailable"] = "unknown"
    version: str | None = None


class Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str
    target: str | None = None
    syntax: str
    status: str
    page: int | None = None
    fragment: str | None = None


class WorksetReport(BaseModel):
    entry: str
    proof: str
    original: str
    members: list[Member]
    references: list[Reference]
    complete: bool
    unresolved: int
    unsynced: int
    duplicate_names: int
    pdf_pages: int
    external: int
    nonstandard: int
    total_bytes: int
    remote_access: Literal["unknown"] = "unknown"


def canonical(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _key(key: str) -> str:
    return unicodedata.normalize("NFC", key).casefold()


def allowed_path(ws: FileWorkspace, relative: str) -> Path:
    path = checked_path(ws.root, relative)
    name = path.relative_to(ws.root)
    parts = tuple(_key(p) for p in name.parts)
    if any(p in {".larksync_trash", "_larksync_md_mirror"} for p in parts):
        raise WorkspaceError("保留目录不能作为工作集来源")
    if (
        is_temporary_local_name(path.name)
        or in_protected_history(path)
        or (ws.ignore_hidden and is_hidden_or_cache_relative_path(name))
    ):
        raise WorkspaceError("隐藏或临时文件未纳入")
    for rule in ws.task.ignored_subpaths:
        steps = tuple(_key(p) for p in PurePosixPath(rule.replace("\\", "/")).parts)
        if steps and parts[: len(steps)] == steps:
            raise WorkspaceError("引用路径被明确忽略")
    for other in ws.roots:
        if other != ws.root and other.is_relative_to(ws.root) and path.is_relative_to(other):
            raise WorkspaceError("引用位于另一个同步任务内")
    return path


def _parts(value: str, base: PurePosixPath) -> str | None:
    if value.startswith(("/", "\\")) or PureWindowsPath(value).drive or ":" in value:
        return None
    current = list(base.parts)
    for part in value.replace("\\", "/").split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if not current:
                return None
            current.pop()
        elif (
            part.endswith((" ", "."))
            or any(ord(c) < 32 or c in '<>:"|?*' for c in part)
            or (os.name == "nt" and hasattr(os.path, "isreserved") and os.path.isreserved(part))
        ):
            return None
        else:
            current.append(part)
    return "/".join(current) or None


def _wiki_names(ws: FileWorkspace) -> dict[str, list[str]]:
    """Search names once, including permitted files which have not synced yet."""
    index: dict[str, list[str]] = {}
    todo = [ws.root]
    while todo:
        parent = todo.pop()
        with os.scandir(parent) as entries:
            for item in entries:
                path = Path(item.path)
                relative = path.relative_to(ws.root)
                try:
                    if item.is_dir(follow_symlinks=False):
                        allowed_path(ws, (relative / "wiki-probe").as_posix())
                        todo.append(path)
                    elif item.is_file(follow_symlinks=False):
                        name = relative.as_posix()
                        allowed_path(ws, name)
                        index.setdefault(_key(item.name), []).append(name)
                except WorkspaceError:
                    continue
    return index


def resolve(
    ws: FileWorkspace,
    source: str,
    item: Destination,
    links: dict[str, SyncLinkItem],
    wiki: Callable[[], dict[str, list[str]]],
) -> Reference:
    def result(status: str, target: str | None = None, fragment: str = ""):
        return Reference(
            source=source,
            target=target,
            status=status,
            syntax=item.syntax,
            fragment=fragment[:512] or None,
            page=pdf_page(fragment) if target and target.lower().endswith(".pdf") else None,
        )

    token = item.value.strip()
    if item.syntax == "unresolved" or not token:
        return result("malformed")
    if token.startswith("#"):
        return result("anchor")
    scheme = _SCHEME.match(token)
    if scheme:
        kind = scheme[1].lower()
        if kind in {"http", "https", "mailto", "ftp", "tel"}:
            return result("external")
        if kind == "data":
            return result("embedded")
        return result("outside")
    pathname, _, fragment = token.partition("#")
    try:
        raw = unquote(pathname.partition("?")[0], errors="strict")
        fragment = unquote(fragment, errors="strict")
    except UnicodeError:
        return result("malformed")
    if not raw or raw.endswith(("/", "\\")):
        return result("malformed")
    if item.syntax == "wiki" and not PurePosixPath(raw).suffix:
        raw += ".md"
    relative = _parts(raw, PurePosixPath(source).parent)
    if not relative:
        return result("outside")
    options = [relative]
    if item.syntax == "wiki" and not raw.startswith((".", "/", "\\")):
        rootname = _parts(raw, PurePosixPath())
        if rootname and rootname != relative:
            options.append(rootname)
        # A bare wiki title can refer to different documents. Never select by mtime.
        if "/" not in raw and "\\" not in raw:
            try:
                options.extend(wiki().get(_key(raw), []))
            except OSError:
                return result("unreadable", relative, fragment)
    files = {}
    blocked = False
    for option in dict.fromkeys(options):
        try:
            path = allowed_path(ws, option)
            link = links.get(_key(option))
            if link:
                actual = natural_path(path, link.cloud_type, link.cloud_name)
                allowed_path(ws, actual.relative_to(ws.root).as_posix())
                if link.account_id != ws.task.account_id or link.task_id != ws.task.id:
                    raise WorkspaceError("引用不属于此任务")
            if path.is_file():
                files[path] = option
        except (OSError, ValueError, WorkspaceError):
            blocked = True
    if blocked:
        return result("excluded")
    if len(files) > 1:
        return result("ambiguous", relative, fragment)
    if not files:
        return result("missing", relative, fragment)
    return result("local", next(iter(files.values())), fragment)


def inspect_graph(ws: FileWorkspace, bound: BoundFile, bindings: list[SyncLinkItem]) -> WorksetReport:
    links = {
        _key(Path(l.local_path).relative_to(ws.root).as_posix()): l
        for l in bindings
        if Path(l.local_path).is_relative_to(ws.root)
    }

    @cache
    def wiki():
        return _wiki_names(ws)

    queue = deque([bound.relative])
    unreadable = set()
    seen: dict[str, str] = {}
    members = []
    refs = []
    while queue:
        relative = queue.popleft()
        identity = _key(relative)
        if identity in seen:
            if seen[identity] != relative and not (ws.root / relative).samefile(ws.root / seen[identity]):
                raise WorkspaceError("多个路径在目标文件系统中可能重名，未确认工作集")
            continue
        if len(seen) >= MAX_FILES:
            raise WorkspaceError("工作集文件数超过单次核验上限，请拆分后重试")
        seen[identity] = relative
        try:
            path = allowed_path(ws, relative)
            if not path.is_file():
                raise FileNotFoundError()
            digest, size, _ = signature(path)
            mod = path.stat().st_mtime_ns
        except (OSError, WorkspaceError):
            if relative == bound.relative:
                raise WorkspaceError("主文件无法读取，请检查本地文件")
            unreadable.add(identity)
            continue
        link = links.get(identity)
        row = ws.row(link) if link else None
        status = "unbound"
        if row:
            if link.review_pending:
                status = "pending"
            elif link.protected_binding:
                status = "protected"
            else:
                status = "confirmed" if digest == link.local_hash else "changed"
        members.append(
            Member(
                path=relative,
                sha256=digest,
                size=size,
                modified_ns=mod,
                baseline=status,
                binding=row.binding if row else "",
                kind=row.kind if row else "",
            )
        )
        if path.suffix.lower() not in MARKDOWN:
            continue
        if size > MAX_MARKDOWN:
            refs.append(Reference(source=relative, syntax="file", status="too_large"))
            continue
        try:
            data = path.read_bytes()
        except OSError:
            refs.append(Reference(source=relative, syntax="file", status="unreadable"))
            continue
        if hashlib.sha256(data).hexdigest() != digest:
            raise WorkspaceError("解析时文件已变化，请重新核对")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            refs.append(Reference(source=relative, syntax="file", status="encoding"))
            continue
        if "\0" in text:
            refs.append(Reference(source=relative, syntax="file", status="encoding"))
            continue
        for item in destinations(text):
            ref = resolve(ws, relative, item, links, wiki)
            refs.append(ref)
            if len(refs) > MAX_REFERENCES:
                raise WorkspaceError("引用次数超过单次核验上限，请拆分后重试")
            if ref.status == "local":
                queue.append(ref.target)
    for reference in refs:
        if reference.status == "local" and reference.target:
            identity = _key(reference.target)
            if identity in unreadable:
                reference.status = "unreadable"
            else:
                # The original spelling and fragment remain in the Markdown.
                # The manifest resolves all Windows aliases to a single member.
                reference.target = seen[identity]
    if not members or members[0].binding != bound.binding:
        raise WorkspaceError("主文件关系已改变，请重新核对")
    names = Counter(_key(PurePosixPath(m.path).name) for m in members)
    unresolved = sum(r.status not in OK for r in refs)
    proof = hashlib.sha256(
        canonical([bound.binding, [m.model_dump() for m in members], [r.model_dump() for r in refs]])
    ).hexdigest()
    return WorksetReport(
        entry=bound.relative,
        proof=proof,
        original=members[0].baseline,
        members=members,
        references=refs,
        complete=not unresolved,
        unresolved=unresolved,
        unsynced=sum(m.baseline != "confirmed" for m in members),
        duplicate_names=sum(n > 1 for n in names.values()),
        pdf_pages=sum(r.page is not None for r in refs),
        external=sum(r.status == "external" for r in refs),
        nonstandard=sum(r.syntax == "nonstandard" for r in refs),
        total_bytes=sum(m.size for m in members),
    )
