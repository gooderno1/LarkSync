import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_legacy_file_bindings import isolated_links  # noqa: F401
from test_worksets import desk

from src.services.drive_service import DriveFile, DriveFileList
from src.services.file_workspace import WorkspaceError
from src.services.transfer_guard import fingerprint
from src.services.worksets import CloudProof

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "sample,required",
    [
        ("| A | B |\n|---|---|\n| ![[../a.pdf#page=4|copy]] | [p](../b.pdf#page=9) |", {"a.pdf", "b.pdf"}),
        ("| A | B |\n|---|---|\n| first | second | [p](../b.pdf#page=9) |", {"b.pdf"}),
        ("<img srcset='../a,b.png 1x, ../c.png 2x'>", {"a,b.png", "c.png"}),
        ("[[main.md|again]] [normal](../docs/main.md)", set()),
        ("[pdf](../A.pdf#page=3) [same](../a.pdf#page=42)", {"a.pdf"}),
        ("[pdf](../a.pdf#page=3) [cycle](../docs/MAIN.md)", {"a.pdf"}),
        ("[<https://example.invalid>](../a.pdf)", {"a.pdf"}),
        ("[x](<../data.pdf> 't') [y](../abc_(foo).pdf#page=2)", {"data.pdf", "abc_(foo).pdf"}),
    ],
)
async def test_roundtrip(tmp_path, links, sample, required):
    svc, bound, root = await desk(tmp_path, links, sample.encode())
    for p in required | {"a", "docs/b.png"}:
        (root / p).write_bytes(p.encode())
    report = await svc.inspect(bound)
    if ("MAIN.md" in sample and not (root / "docs/MAIN.md").is_file()) or (
        "A.pdf" in sample and not (root / "A.pdf").is_file()
    ):
        assert not report.complete
        return
    assert report.complete
    pin = await svc.pin(bound, report.proof)
    out = Path((await svc.restore(pin.id)).directory)
    assert all((out / p).is_file() for p in required), (
        sample,
        report.references,
        [m.path for m in report.members],
    )


async def test_unreadable_dependency_still_can_pin_file(tmp_path, links, monkeypatch):
    import src.services.reference_graph as graph

    svc, bound, root = await desk(tmp_path, links, b"[x](../locked.txt)")
    (root / "locked.txt").write_bytes(b"locked")
    sig = graph.signature

    def cannot_open(p):
        if p.name == "locked.txt":
            raise PermissionError()
        return sig(p)

    monkeypatch.setattr(graph, "signature", cannot_open)
    report = await svc.inspect(bound)
    assert not report.complete
    assert (await svc.pin(bound, report.proof, mode="file")).files == 1


async def test_one_mapped_wiki_is_not_proof_of_a_unique_name(tmp_path, links):
    svc, bound, root = await desk(tmp_path, links, b"[[Note]]")
    for name in ("left", "right"):
        (root / name).mkdir()
        (root / name / "Note.md").write_text(name)
    first = root / "left/Note.md"
    await links.upsert_link(
        str(first), "left", "file", "task", local_hash=fingerprint(first), local_size=first.stat().st_size
    )
    report = await svc.inspect(bound)
    assert not report.complete and report.references[0].status == "ambiguous"
    (root / "right/Note.md").unlink()
    report = await svc.inspect(bound)
    assert report.complete and report.references[0].target == "left/Note.md"


async def test_recovery_after_root_gone(tmp_path, links):
    svc, bound, root = await desk(
        tmp_path, links, b"[x](../p.pdf#page=7) [y](../duplicate/p.pdf#page=3) [next](chapter.md)"
    )
    (root / "p.pdf").write_bytes(b"identical")
    (root / "duplicate").mkdir()
    (root / "duplicate/p.pdf").write_bytes(b"identical")
    (root / "docs/chapter.md").write_bytes(b"[back](main.md) [leaf](../p.pdf#page=1)")
    report = await svc.inspect(bound)
    assert report.complete and report.pdf_pages == 3 and report.duplicate_names == 1
    pin = await svc.pin(bound, report.proof)
    assert pin.files == 4 and len(list((svc.storage() / "objects").glob("*/*"))) == 3
    await links.delete_by_local_path(str(bound.path))
    paths = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert root == tmp_path / "work"
    for path in paths:
        (root / path).unlink()
    (root / "docs").rmdir()
    (root / "duplicate").rmdir()
    root.rmdir()
    assert (await svc.listing())[0].id == pin.id
    out = Path((await svc.restore(pin.id)).directory)
    assert all((out / p).read_bytes() == data for p, data in paths.items())
    assert not root.exists()


async def test_interrupted_manifest_preserves_prior(tmp_path, links, monkeypatch):
    svc, bound, root = await desk(tmp_path, links, b"[x](../p.pdf)")
    pdf = root / "p.pdf"
    pdf.write_bytes(b"version1")
    first = await svc.pin(bound, (await svc.inspect(bound)).proof)
    pdf.write_bytes(b"version2")
    proof = (await svc.inspect(bound)).proof
    original = os.rename

    def injected(src, dst, *args, **kwargs):
        if Path(src).name == "manifest":
            raise OSError("interrupted")
        return original(src, dst, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "rename", injected)
        with pytest.raises(WorkspaceError):
            await svc.pin(bound, proof)
    assert [p.id for p in await svc.listing()] == [first.id]
    assert (Path((await svc.restore(first.id)).directory) / "p.pdf").read_bytes() == b"version1"
    second = await svc.pin(bound, proof)
    assert (
        second.id != first.id
        and (Path((await svc.restore(second.id)).directory) / "p.pdf").read_bytes() == b"version2"
    )
    assert pdf.read_bytes() == b"version2"


@pytest.mark.parametrize("change", ["new", "unknown", "same", "local"])
async def test_docx_revision_distinguish(tmp_path, links, change):
    svc, bound, root = await desk(tmp_path, links, b"[x](../a.md)")
    doc = root / "a.md"
    doc.write_bytes(b"one")
    await links.upsert_link(
        str(doc),
        "doc",
        "docx",
        "task",
        local_hash=fingerprint(doc),
        local_size=3,
        cloud_name="a",
        cloud_revision=("legacy" if change == "unknown" else "base|r=7"),
    )
    if change == "local":
        doc.write_bytes(b"two")
    report = await svc.inspect(bound)
    assert report.complete and report.members[1].baseline == ("changed" if change == "local" else "confirmed")

    async def ls(folder, **kwargs):
        if folder == "root":
            return DriveFileList(
                files=[
                    DriveFile(type="folder", name="docs", token="inner"),
                    DriveFile(type="docx", name="a", token="doc"),
                ]
            )
        assert folder == "inner"
        return DriveFileList(files=[DriveFile(type="file", name="main.md", token="primary")])

    drive = SimpleNamespace(list_files=AsyncMock(side_effect=ls))
    files = SimpleNamespace(matches_file=AsyncMock(return_value=True))
    docs = SimpleNamespace(read_revision=AsyncMock(return_value=8 if change == "new" else 7))
    result = await svc.verify(bound, report.proof, CloudProof(drive, files, docs))
    assert result.members[0].cloud == "same"
    expected = {"new": "different", "unknown": "unavailable", "same": "revision", "local": "revision"}[change]
    assert result.members[1].cloud == expected, result.members[1].model_dump()


async def test_escaped_wiki_alias_does_not_consume_the_page(tmp_path, links):
    content = "| Key | Value |\n|---|---|\n| ![[../figure.pdf#page=42\\|caption]] | [[../next.md\\|next]] |"
    svc, bound, root = await desk(tmp_path, links, content.encode())
    (root / "figure.pdf").write_bytes(b"data")
    (root / "next.md").write_text("next")
    report = await svc.inspect(bound)
    assert report.complete and report.pdf_pages == 1 and report.references[0].page == 42
    assert [r.target for r in report.references] == ["figure.pdf", "next.md"]


def _redirect(target: Path, link: Path):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _remove_redirect(link: Path):
    if os.name == "nt":
        link.rmdir()
    else:
        link.unlink()


async def test_reparse_points_cannot_import_or_export_outside_workspace(tmp_path, links):
    svc, bound, root = await desk(tmp_path, links, b"[ref](../redirect/outside.pdf)")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.pdf").write_bytes(b"private")
    _redirect(outside, root / "redirect")
    try:
        report = await svc.inspect(bound)
        assert not report.complete and report.references[0].status == "excluded"
        assert len(report.members) == 1
        pin = await svc.pin(bound, report.proof, mode="file")
    finally:
        _remove_redirect(root / "redirect")
    destination = svc.storage() / "recovered"
    _redirect(outside, destination)
    try:
        with pytest.raises(WorkspaceError):
            await svc.restore(pin.id)
        assert [p.name for p in outside.iterdir()] == ["outside.pdf"]
    finally:
        _remove_redirect(destination)
