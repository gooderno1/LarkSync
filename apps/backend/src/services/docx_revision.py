"""Guard a single Docx operation without sharing mutable revision state between tasks."""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator

if TYPE_CHECKING:
    from src.services.docx_references import ReferencePlan


def parse_revision(value: str | None) -> int | None:
    suffix = (value or "").partition("|r=")[2]
    return int(suffix) if suffix.isdecimal() else None


def stamp_revision(value: str | None, revision: int | None) -> str | None:
    if not revision:
        return value
    return f"{(value or '').partition('|r=')[0]}|r={revision}"


@dataclass
class DocumentWrite:
    service: Any
    document: str
    revision: int | None
    task: Any = None
    references: ReferencePlan | None = None

    async def verify(self) -> None:
        if self.revision and await self.service.read_revision(self.document) != self.revision:
            raise RuntimeError("云文档版本发生变化，停止后续写入，请核对双方内容")

    def advance(self, payload: dict) -> None:
        data = payload.get("data")
        revision = data.get("document_revision_id") if isinstance(data, dict) else None
        if type(revision) is not int or revision <= (self.revision or 0):
            raise RuntimeError("云文档写入缺少有效版本回执，请核对结果")
        self.revision = revision


_active: ContextVar[DocumentWrite | None] = ContextVar("docx_write", default=None)


def active_write() -> DocumentWrite | None:
    return _active.get()


async def read_revision(service: Any, document: str) -> int | None:
    reader = getattr(service, "read_revision", None)
    return await reader(document) if callable(reader) else None


@asynccontextmanager
async def write_session(
    service: Any, document: str, baseline: str | None, *, task: Any = None,
    references: ReferencePlan | None = None,
) -> AsyncIterator[DocumentWrite]:
    current = await read_revision(service, document)
    expected = parse_revision(baseline)
    if expected and current != expected:
        raise RuntimeError("云文档版本不同于已同步版本，请先检查云端修改")
    guard = DocumentWrite(service, document, current, task, references)
    marker = _active.set(guard)
    try:
        yield guard
        await guard.verify()
    finally:
        _active.reset(marker)
