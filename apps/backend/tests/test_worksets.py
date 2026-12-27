"""End-to-end local working set preservation, with no business or network data."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_legacy_file_bindings import isolated_links, task  # noqa: F401

from src.services.file_workspace import FileWorkspace, WorkspaceError
from src.services.sync_path_mode import PathSyncRule
from src.services.transfer_guard import fingerprint
from src.services.worksets import Worksets

pytestmark = pytest.mark.asyncio


async def desk(tmp_path, links, content=b"# Sample\r\n", relative="docs/main.md", **kwargs):
    root = tmp_path / "work"
    path = root / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    t = task(root, sync_mode="bidirectional", **kwargs)
    ws = FileWorkspace(t, links)
    row = ws.row(
        await links.upsert_link(
            str(path),
            "primary",
            "file",
            t.id,
            cloud_name=path.name,
            local_size=len(content),
            local_hash=fingerprint(path),
        )
    )
    return Worksets(ws), await ws.resolve(row.path, row.binding), root


async def test_incident_shape_round_trip_graph_and_identity_after_loss(tmp_path, links):
    # Two levels and distinct relative paths. Deliberately repeat references.
    rows = ["\ufeff# Review", "", "| Attachment |", "|---|"]
    expected = {}
    for n in range(11):
        name = f"notes/{n:02}.md"
        expected[name] = f"note {n}".encode()
        rows.append(f"| [note](../{name}) |")
    for n in range(233):
        group = n % 10
        name = f"v{group // 5 + 1}/file {group % 5}.pdf"
        expected[name] = f"revision {group}".encode()
        fragment = f"#page={n + 1}" if n < 166 else ""
        rows.append(f"| [entry](../{name.replace(' ', '%20')}{fragment}) |")
    data = ("\r\n".join(rows) + "\r\n").encode()
    svc, bound, root = await desk(tmp_path, links, data)
    for name, payload in expected.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(payload)
    report = await svc.inspect(bound)
    assert report.complete and len(report.references) == 244
    assert report.pdf_pages == 166 and report.duplicate_names == 5
    assert len(report.members) == 22 and report.original == "confirmed"
    assert report.unsynced == 21 and report.remote_access == "unknown"
    assert [r.page for r in report.references if r.page] == list(range(1, 167))
    pin = await svc.pin(bound, report.proof)
    assert pin.files == 22 and pin.links == 244 and pin.pdf_pages == 166
    assert (await svc.pin(bound, report.proof)).id == pin.id
    for path in root.rglob("*"):
        if path.is_file():
            path.unlink()
    await links.delete_by_local_path(str(bound.path))
    assert (await svc.listing())[0].id == pin.id
    result = await svc.restore(pin.id)
    dest = Path(result.directory)
    assert not dest.is_relative_to(root) and (dest / bound.relative).read_bytes() == data
    assert {k: (dest / k).read_bytes() for k in expected} == expected
    assert result.verified == 22 and result.references == 244 and not bound.path.exists()
    assert result.directory != (await svc.restore(pin.id)).directory


async def test_transitive_links_cycles_html_wiki_spaces_anchor_and_code(tmp_path, links):
    raw = r"""# Main
[a][ref] [a][ref]
[ref note](../notes/note.md#section)
![[../assets/figure one.png|图]]
<img alt="chart" src="../assets/figure%20one.png">
[space](../paper work (2).pdf#page=17)
[local](#part)
[ext](https://example.invalid/content?secret=ignore)
![inline](data:image/png;base64,QUJD)
[inline](<../paper work (2).pdf#page=8> "title")
<a href="../paper%20work%20(2).pdf#page=12">Text</a>
"""
    raw += (
        "\n"
        + chr(96)
        + "[not](broken)"
        + chr(96)
        + "\n\n~~~md\n![ignore](outside)\n~~~\n\n[ref]: ../notes/note.md\n"
    )
    svc, bound, root = await desk(tmp_path, links, raw.encode())
    (root / "notes").mkdir()
    (root / "notes/note.md").write_text("[back](../docs/main.md)\n[leaf](../leaf.txt)")
    (root / "assets").mkdir()
    (root / "assets/figure one.png").write_bytes(b"picture")
    (root / "paper work (2).pdf").write_bytes(b"paper")
    (root / "leaf.txt").write_bytes(b"leaf")
    report = await svc.inspect(bound)
    assert report.complete and len(report.members) == 5
    assert {r.page for r in report.references if r.page} == {8, 12, 17}
    assert len([r for r in report.references if r.target == "notes/note.md"]) == 3
    assert len([r for r in report.references if r.target == "assets/figure one.png"]) == 2
    assert report.external == 1 and report.pdf_pages == 3
    assert "secret" not in report.model_dump_json()
    pin = await svc.pin(bound, report.proof)
    assert (Path((await svc.restore(pin.id)).directory) / bound.relative).read_bytes() == raw.encode()


@pytest.mark.parametrize(
    "target",
    [
        "../../outside.bin",
        "%2e%2e/%2E%2E/outside.bin",
        "file:///C:/file",
        "C:%5Cdata%5Ca",
        "//example.invalid/file",
        "../ignore/private.bin",
        "../.larksync_trash/private.bin",
        "../missing.pdf",
        "../missing/",
        "../hidden/data.txt",
        "../assets/ignore.png",
        "../example.pdf:ads",
        "../%00bad",
        "../%EF%BB%BFmissing",
    ],
)
async def test_unavailable_reference_does_not_silently_create_complete_archive(tmp_path, links, target):
    svc, bound, root = await desk(
        tmp_path,
        links,
        f"[ref]({target})".encode(),
        ignored_subpaths=["ignore", "assets/ignore.png", "hidden"],
    )
    for name in ("ignore/private.bin", "hidden/data.txt", ".larksync_trash/private.bin", "assets/ignore.png"):
        file = root / name
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b"restricted")
    (tmp_path / "outside.bin").write_bytes(b"outside")
    report = await svc.inspect(bound)
    assert not report.complete and report.unresolved > 0 and len(report.members) == 1
    with pytest.raises(WorkspaceError):
        await svc.pin(bound, report.proof)
    assert not await svc.listing()
    pin = await svc.pin(bound, report.proof, mode="file")
    assert pin.mode == "file" and pin.files == 1
    assert (await svc.restore(pin.id)).verified == 1


async def test_changed_dependency_same_size_time_invalidates_preview_and_no_overwrite(tmp_path, links):
    svc, bound, root = await desk(tmp_path, links, b"[foo](../data.zip)")
    file = root / "data.zip"
    file.write_bytes(b"old")
    report = await svc.inspect(bound)
    pin = await svc.pin(bound, report.proof)
    before = file.stat()
    file.write_bytes(b"new")
    os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(WorkspaceError):
        await svc.pin(bound, report.proof)
    newer = await svc.inspect(bound)
    second = await svc.pin(bound, newer.proof)
    assert second.id != pin.id
    assert len(list((svc.storage() / "objects").glob("*/*"))) == 3
    old = Path((await svc.restore(pin.id)).directory)
    assert (old / "data.zip").read_bytes() == b"old" and file.read_bytes() == b"new"
    assert (Path((await svc.restore(second.id)).directory) / "data.zip").read_bytes() == b"new"


@pytest.mark.parametrize("damage", ["object", "manifest", "missing"])
async def test_corrupt_archives_fail_closed(tmp_path, links, damage):
    svc, bound, root = await desk(tmp_path, links)
    entry = await svc.pin(bound, (await svc.inspect(bound)).proof)
    blob = next((svc.storage() / "objects").glob("*/*"))
    if damage == "manifest":
        (svc.storage() / "manifests" / (entry.id + ".json")).write_bytes(b"{}")
    elif damage == "object":
        blob.write_bytes(b"substituted")
    else:
        blob.unlink()
    with pytest.raises(WorkspaceError):
        await svc.restore(entry.id)
    assert not list((svc.storage() / "recovered").glob("*/docs/main.md"))
    assert bound.path.read_bytes() == b"# Sample\r\n"


async def test_cannot_use_other_task_archive_or_recover_inside_another_root(tmp_path, links):
    svc, bound, root = await desk(tmp_path, links)
    entry = await svc.pin(bound, (await svc.inspect(bound)).proof)
    other = task(root)
    other.id = "another"
    reuse = Worksets(FileWorkspace(other, links))
    assert not await reuse.listing()
    with pytest.raises(WorkspaceError):
        await reuse.restore(entry.id)
    blocked = Worksets(FileWorkspace(svc.ws.task, links, roots=(tmp_path / "private",)))
    with pytest.raises(WorkspaceError):
        await blocked.restore(entry.id)


async def test_hidden_asset_excluded_and_resource_direction_not_widened(tmp_path, links):
    svc, bound, root = await desk(
        tmp_path,
        links,
        b"[a](../.hidden/a)\n[b](../attachments/b)",
        path_sync_rules=[PathSyncRule(path="attachments", kind="folder", sync_mode="download_only")],
    )
    for name in (".hidden/a", "attachments/b"):
        (root / name).parent.mkdir()
        (root / name).write_bytes(b"same")
    report = await svc.inspect(bound)
    assert not report.complete and report.unresolved == 1
    assert set(m.path for m in report.members) == {"docs/main.md", "attachments/b"}


@pytest.mark.parametrize("remote", ["same", "different", "unavailable", "upload_only"])
async def test_remote_check_is_explicit_bounded_and_never_claims_clickability(tmp_path, links, remote):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.services.drive_service import DriveFile, DriveFileList
    from src.services.worksets import CloudProof

    svc, bound, root = await desk(
        tmp_path, links, b"[link](../other.pdf#page=7) [external](https://example.invalid)"
    )
    (root / "other.pdf").write_bytes(b"appendix")
    await links.upsert_link(
        str(root / "other.pdf"),
        "secondary",
        "file",
        "task",
        local_hash=fingerprint(root / "other.pdf"),
        local_size=8,
        cloud_name="other.pdf",
    )
    if remote == "upload_only":
        svc.ws.task.path_sync_rules = [PathSyncRule(path="other.pdf", kind="file", sync_mode="upload_only")]

    async def lookup(folder, **kwargs):
        if folder == "root":
            return DriveFileList(
                files=[
                    DriveFile(type="folder", name="docs", token="inside"),
                    DriveFile(type="file", name="other.pdf", token="secondary"),
                ]
            )
        assert folder == "inside"
        return DriveFileList(files=[DriveFile(type="file", name="main.md", token="primary")])

    async def compare(token, **kwargs):
        if token == "primary":
            return True
        if remote == "unavailable":
            raise RuntimeError("private error")
        return remote == "same"

    drive = SimpleNamespace(list_files=AsyncMock(side_effect=lookup))
    files = SimpleNamespace(matches_file=AsyncMock(side_effect=compare))
    proof = CloudProof(drive, files, SimpleNamespace())
    result = await svc.inspect(bound)
    drive.list_files.assert_not_awaited()
    files.matches_file.assert_not_awaited()
    report = await svc.verify(bound, result.proof, proof)
    assert report.remote_access == "unknown"
    assert [m.cloud for m in report.members] == ["same", "unavailable" if remote == "upload_only" else remote]
    assert files.matches_file.await_count == (1 if remote == "upload_only" else 2)
    assert "private error" not in report.model_dump_json()
    assert result.proof == report.proof
    old = report.proof
    (root / "other.pdf").write_bytes(b"appendIX")
    with pytest.raises(WorkspaceError):
        await svc.verify(bound, old, proof)


async def test_no_access_to_unauthorized_paths_or_cloud_identifiers_when_pinning(
    tmp_path, links, monkeypatch
):
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import FastAPI

    from src.api import file_workspace as api
    from src.api import sync_tasks as sync

    svc, bound, root = await desk(tmp_path, links)
    monkeypatch.setattr(sync.service, "get_task", AsyncMock(return_value=svc.ws.task))
    monkeypatch.setattr(sync.service, "local_roots_for_protection", AsyncMock(return_value=(root,)))
    monkeypatch.setattr(sync.runner, "_link_service", links)
    monkeypatch.setattr(api, "FeishuClient", lambda: pytest.fail("offline must remain offline"))
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://local.test"
    ) as http:
        prefix = "/sync/tasks/task/files/"
        selection = {"path": bound.relative, "binding": bound.binding}
        response = await http.post(prefix + "references", json=selection)
        assert response.status_code == 200
        assert "primary" not in response.text
        pin = {**selection, "proof": response.json()["proof"], "mode": "workset"}
        assert (await http.post(prefix + "pin", json={**pin, "destination": "../bad"})).status_code == 422
        with sync.runner.file_operation("task"):
            assert (await http.post(prefix + "pin", json=pin)).status_code == 409
        record = (await http.post(prefix + "pin", json=pin)).json()
        await links.delete_by_local_path(str(bound.path))
        bound.path.unlink()
        assert (await http.get(prefix + "pins")).json()[0]["id"] == record["id"]
        assert (await http.post(prefix + "recover", json={"id": "../abc"})).status_code == 422
        assert (
            await http.post(prefix + "recover", json={"id": record["id"], "path": "x"})
        ).status_code == 422
        recovered = (await http.post(prefix + "recover", json={"id": record["id"]})).json()
        assert (Path(recovered["directory"]) / bound.relative).exists() and not bound.path.exists()


async def test_cannot_reconfirm_a_damaged_pin_as_an_idempotent_success(tmp_path, links):
    svc, bound, _ = await desk(tmp_path, links)
    proof = (await svc.inspect(bound)).proof
    first = await svc.pin(bound, proof)
    blob = next((svc.storage() / "objects").glob("*/*"))
    blob.unlink()
    with pytest.raises(WorkspaceError):
        await svc.restore(first.id)
    fixed = await svc.pin(bound, proof)
    assert fixed.id == first.id and fixed.repaired == 1
    assert blob.read_bytes() == bound.path.read_bytes()
    assert (await svc.restore(first.id)).verified == 1
    blob.write_bytes(b"corrupted")
    with pytest.raises(WorkspaceError):
        await svc.pin(bound, proof)
    assert blob.read_bytes() == b"corrupted"


async def test_mid_pin_editor_detected_even_with_stable_size_and_time(tmp_path, links, monkeypatch):
    from src.services import workset_archive as archive

    svc, bound, root = await desk(tmp_path, links, b"[d](../a.bin)")
    (root / "a.bin").write_bytes(b"123")
    before = bound.path.stat()
    proof = (await svc.inspect(bound)).proof
    old = archive.copy_verified

    def race(source, dest, expected):
        old(source, dest, expected)
        if source.name == "a.bin":
            bound.path.write_bytes(b"[e](../a.bin)")
            os.utime(bound.path, ns=(before.st_atime_ns, before.st_mtime_ns))

    monkeypatch.setattr(archive, "copy_verified", race)
    with pytest.raises(WorkspaceError):
        await svc.pin(bound, proof)
    assert not await svc.listing()
    assert bound.path.read_bytes() == b"[e](../a.bin)"


async def test_restore_io_error_leaves_no_success_path_and_is_repeatable(tmp_path, links, monkeypatch):
    from src.services import workset_archive as archive

    svc, bound, root = await desk(tmp_path, links, b"[d](../a.bin)")
    (root / "a.bin").write_bytes(b"123")
    pin = await svc.pin(bound, (await svc.inspect(bound)).proof)
    old = archive.copy_verified

    def full(source, dest, expected):
        if dest.name == "a.bin":
            raise OSError("out of space")
        old(source, dest, expected)

    with monkeypatch.context() as m:
        m.setattr(archive, "copy_verified", full)
        with pytest.raises(WorkspaceError):
            await svc.restore(pin.id)
    assert not list((svc.storage() / "recovered").iterdir())
    assert (await svc.restore(pin.id)).verified == 2


async def test_references_to_nested_tasks_and_ambiguous_wiki_titles_are_not_guessed(tmp_path, links):
    svc, bound, root = await desk(tmp_path, links, b"[[Note]] [other](../nested/private.txt)")
    for name in ("left/Note.md", "right/Note.md", "nested/private.txt"):
        path = root / name
        path.parent.mkdir()
        path.write_bytes(b"body")
        if name.endswith(".md"):
            await links.upsert_link(
                str(path), name, "file", "task", local_hash=fingerprint(path), local_size=4
            )
    guarded = Worksets(FileWorkspace(svc.ws.task, links, roots=(root / "nested",)))
    report = await guarded.inspect(bound)
    assert [r.status for r in report.references] == ["ambiguous", "excluded"]
    assert len(report.members) == 1 and not report.complete
