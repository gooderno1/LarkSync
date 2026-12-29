from pathlib import Path
from types import SimpleNamespace

import pytest

from src.services.sync_path_mode import (
    PathSyncRule, allows_resource_upload, can_delete_path, path_supports_direction, resource_scope,
)
from src.services.sync_scope import (
    SyncScope, exceeds_upload_limit, in_scope, is_scope_ancestor, normalize_sync_scope, upload_limit_mib,
)


def policy(base: Path, **scope):
    return SimpleNamespace(local_path=str(base), sync_mode="bidirectional", md_sync_mode="native",
                           path_sync_rules=[], ignored_subpaths=[], sync_scope=SyncScope(**scope))


def test_project_selection_preserves_other_projects_and_dependencies(tmp_path):
    task = policy(tmp_path, root="project", mode="selected", included=[
        {"path": "project/latest", "kind": "folder"}, {"path": r"project\old\report.pdf", "kind": "file"}])
    for path in ("projects/old", "misc.md", "project/latest/result.md", "project/old/report.pdf"):
        assert in_scope(task, tmp_path / path)
    for path in ("project", "project/old"):
        assert not in_scope(task, tmp_path / path)
        assert is_scope_ancestor(task, tmp_path / path)
    for path in ("project/draft.md", "project/latest-old/one", "project/old/report.pdf/x"):
        assert not is_scope_ancestor(task, tmp_path / path)
        assert not path_supports_direction(task, tmp_path / path, "upload")
        assert not path_supports_direction(task, tmp_path / path, "download")
    assert not can_delete_path(task, tmp_path/"project/latest/one", "upload")
    assert not can_delete_path(task, tmp_path/"project", "download", is_directory=True)
    assert can_delete_path(task, tmp_path/"projects/old", "download")
    assert not in_scope(task, tmp_path.parent/"other.md")
    assert not in_scope(policy(tmp_path, mode="selected"), tmp_path/"everything")


def test_size_guard_boundaries_and_deletion_after_local_disappearance(tmp_path):
    task = policy(tmp_path)
    assert upload_limit_mib(task) == 256
    task.default_max_upload_mib = 1
    path = tmp_path/"large.bin"
    path.write_bytes(b"x" * 2**20)
    assert path_supports_direction(task, path, "upload")
    with resource_scope(task):
        assert not allows_resource_upload(path, size=2**20 + 1)
    with path.open("ab") as stream:
        stream.write(b"+")
    assert not path_supports_direction(task, path, "upload")
    assert path_supports_direction(task, path, "download")
    assert not can_delete_path(task, path, "download")
    path.unlink()
    assert not can_delete_path(task, path, "upload", local_size=2**20+1)
    assert can_delete_path(task, path, "upload", local_size=2**20)


def test_exempt_only_lifts_size_not_ignored_or_direction(tmp_path):
    task = policy(tmp_path, mode="selected", included=[{"kind":"folder","path":"latest"}],
                  max_upload_mib=768,
                  size_exempt=[{"kind":"file","path":"old.pdf"},{"kind":"folder","path":"latest/docs"}])
    task.default_max_upload_mib = 128
    assert upload_limit_mib(task) == 768
    assert not exceeds_upload_limit(task, tmp_path/"latest/docs/file", size=900*2**20)
    assert exceeds_upload_limit(task, tmp_path/"latest/docs2/file", size=900*2**20)
    assert not allows_resource_upload(tmp_path/"old.pdf", task)
    task.path_sync_rules = [PathSyncRule(path="latest/docs",kind="folder",sync_mode="download_only")]
    assert not allows_resource_upload(tmp_path/"latest/docs/file", task)
    task.path_sync_rules = []
    task.ignored_subpaths = ["latest/docs"]
    assert not allows_resource_upload(tmp_path/"latest/docs/file", task)


@pytest.mark.parametrize("bad", ["", "../file", "C:escape", "/a", r"\\host\file", "a/../b", "b/*", ".", "foo."])
def test_reject_ambiguous_paths(tmp_path, bad):
    with pytest.raises(ValueError):
        normalize_sync_scope(str(tmp_path), {"size_exempt":[{"path":bad,"kind":"file"}]})


def test_reject_invalid_selection_or_existing_kind(tmp_path):
    (tmp_path/"doc").touch()
    for scope in (
        {"root":"project"}, {"mode":"all", "included":[{"path":"one","kind":"file"}]},
        {"mode":"selected", "root":"a", "included":[{"path":"abc", "kind":"folder"}]},
        {"mode":"selected", "included":[{"path":"doc", "kind":"folder"}]},
        {"mode":"selected", "included":[{"path":"a", "kind":"folder"}]*2},
        {"mode":"selected", "root":"doc"},
        {"max_upload_mib":0}, {"max_upload_mib":True}, {"max_upload_mib":1048577}, {"unknown":[]},
    ):
        with pytest.raises(ValueError):
            normalize_sync_scope(str(tmp_path), scope)


def test_link_created_after_scope_selection_cannot_redirect_transfer(tmp_path, monkeypatch):
    task = policy(tmp_path, mode="selected", included=[{"path":"latest","kind":"folder"}])
    logical = tmp_path/"latest"/"subdir"/"report"
    real = tmp_path/"archive"/"report"
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda path, **kw: real if path == logical else resolve(path, **kw))
    for direction in ("upload", "download"):
        assert not path_supports_direction(task, logical, direction)
