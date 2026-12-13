"""Real Git boundaries for the codex-exec-cloud result transfer."""

import subprocess
from pathlib import Path

import pytest

from auto_coder.codex_exec_cloud_edits import apply_cloud_edit
from auto_coder.worktree_utils import WorkspaceHandoffError, isolated_local_llm_worktree

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout.decode()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    (root / "tracked").write_text("before\n")
    (root / "other").write_text("unrelated\n")
    _git(root, "add", "tracked", "other")
    tree = _git(root, "write-tree").strip()
    base = _git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit-tree", tree, "-m", "base").strip()
    _git(root, "update-ref", "HEAD", base)
    return root


def _response(base: str, patch: str) -> str:
    return f"BASE_COMMIT: {base}\nACTION_SUMMARY: Apply cloud edit\n<<<PATCH>>>\n{patch}<<<END_PATCH>>>"


def _patch(repo: Path) -> str:
    (repo / "tracked").write_text("after\n")
    (repo / "new file").write_bytes(b"\x00binary\xff")
    _git(repo, "add", "tracked", "new file")
    result = _git(repo, "diff", "--cached", "--binary")
    _git(repo, "restore", "--staged", "--worktree", "tracked", "new file")
    return result


def test_real_binary_and_text_edits_reach_only_the_bound_caller(repo: Path, monkeypatch, tmp_path: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    patch = _patch(repo)
    (repo / "other").write_text("staged by the caller\n")
    _git(repo, "add", "other")
    staged = _git(repo, "diff", "--cached")
    with isolated_local_llm_worktree(repo, is_noedit=False) as directory:
        workspace = Path(directory)
        index = (workspace / ".git/index").read_bytes()
        with monkeypatch.context() as mp:
            mp.setenv("GIT_DIR", str(repo / ".git"))
            mp.setenv("GIT_WORK_TREE", str(repo))
            mp.setenv("GIT_INDEX_FILE", str(tmp_path / "foreign-index"))
            assert apply_cloud_edit(workspace, base, _response(base, patch)).summary == "ACTION_SUMMARY: Apply cloud edit"
        assert (workspace / ".git/index").read_bytes() == index
        assert (workspace / "tracked").read_text() == "after\n"
        assert (repo / "tracked").read_text() == "before\n"
        assert not (repo / "new file").exists()
    assert (repo / "new file").read_bytes() == b"\x00binary\xff"
    assert (repo / "tracked").read_text() == "after\n"
    assert (repo / "other").read_text() == "staged by the caller\n"
    assert _git(repo, "diff", "--cached") == staged
    assert _git(repo, "rev-parse", "HEAD").strip() == base


@pytest.mark.parametrize("kind", ["wrong-base", "stale-head", "missing-end", "summary-only", "empty", "corrupt", "partial", "noop", "escape", "disposable", "ignored", "gitlink", "untracked", "staged", "unstaged", "subdirectory"])
def test_reject_incomplete_or_conflicting_edit_without_partial_writes(repo: Path, kind: str) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    patch = _patch(repo)
    target = repo
    response = _response(base, patch)
    if kind == "wrong-base":
        response = _response("f" * 40, patch)
    elif kind == "stale-head":
        base = "f" * 40
        response = _response(base, patch)
    elif kind == "missing-end":
        response = response.removesuffix("<<<END_PATCH>>>")
    elif kind == "summary-only":
        response = "ACTION_SUMMARY: I completed the work"
    elif kind == "empty":
        response = _response(base, "")
    elif kind == "corrupt":
        response = _response(base, patch.removesuffix("+after\n"))
    elif kind == "partial":
        response = _response(base, patch + "diff --git a/next b/next\n")
    elif kind == "noop":
        response = _response(base, patch[patch.index("diff --git a/tracked") :].replace("+after", "+before"))
    elif kind == "escape":
        response = _response(base, patch.replace("new file", "../escaped"))
    elif kind == "gitlink":
        response = _response(base, patch + f"diff --git a/sub b/sub\nnew file mode 160000\n--- /dev/null\n+++ b/sub\n@@ -0,0 +1 @@\n+Subproject commit {base}\n")
    elif kind == "ignored":
        (repo / ".gitignore").write_text("new file\n")
    elif kind == "disposable":
        response = _response(base, patch.replace("new file", ".cache/generated"))
    elif kind == "untracked":
        (repo / "new file").write_text("owned by caller\n")
    elif kind in {"staged", "unstaged"}:
        (repo / "tracked").write_text("edited\n")
        if kind == "staged":
            _git(repo, "add", "tracked")
            (repo / "tracked").write_text("before\n")
    elif kind == "subdirectory":
        target = repo / "inner"
        target.mkdir()
    before = _git(repo, "status", "--porcelain")
    tracked = (repo / "tracked").read_bytes()
    with pytest.raises(WorkspaceHandoffError):
        apply_cloud_edit(target, base, response)
    assert _git(repo, "status", "--porcelain") == before
    assert (repo / "tracked").read_bytes() == tracked
    assert not (repo.parent / "escaped").exists()
    if kind == "untracked":
        assert (repo / "new file").read_text() == "owned by caller\n"
    else:
        assert not (repo / "new file").exists()


def test_cannot_fix_does_not_write(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    result = apply_cloud_edit(repo, base, "CANNOT_FIX\n")
    assert result.summary == "CANNOT_FIX"
    assert result.tree == _git(repo, "rev-parse", "HEAD^{tree}").strip()
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("summary", ["Done", "ACTION_SUMMARY:   ", "CANNOT_FIX", "ACTION_SUMMARY: ok\rcontinued"])
def test_malformed_summary_refuses_valid_patch(repo: Path, summary: str) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    response = _response(base, _patch(repo)).replace("ACTION_SUMMARY: Apply cloud edit", summary)
    with pytest.raises(WorkspaceHandoffError, match="action summary"):
        apply_cloud_edit(repo, base, response)
    assert _git(repo, "status", "--porcelain") == ""


def test_new_ignore_rule_cannot_silently_drop_cloud_addition(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    patch = _patch(repo)
    (repo / ".gitignore").write_text("new file\n")
    _git(repo, "add", ".gitignore")
    patch += _git(repo, "diff", "--cached")
    _git(repo, "restore", "--staged", "--worktree", ".gitignore")
    with pytest.raises(WorkspaceHandoffError, match="hides additions"):
        with isolated_local_llm_worktree(repo, is_noedit=False) as directory:
            apply_cloud_edit(Path(directory), base, _response(base, patch))
    assert not (repo / ".gitignore").exists()
    assert not (repo / "new file").exists()
    assert (repo / "tracked").read_text() == "before\n"
    assert _git(repo, "status", "--porcelain") == ""


@pytest.fixture
def cloud(repo: Path, tmp_path: Path) -> Path:
    root = tmp_path / "cloud"
    subprocess.run(["git", "clone", "--quiet", str(repo), str(root)], check=True, capture_output=True)
    return root


def _cumulative_response(cloud: Path, base: str) -> str:
    _git(cloud, "add", "--all")
    return _response(base, _git(cloud, "diff", "--cached", "--binary", base))


def test_cumulative_turns_update_prior_paths_without_changing_local_index_or_head(repo: Path, cloud: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "other").write_text("caller staged\n")
    _git(repo, "add", "other")
    (repo / "other").write_text("caller staged and unstaged\n")
    (repo / "unrelated local").write_text("keep this\n")
    index = (repo / ".git/index").read_bytes()
    staged = _git(repo, "diff", "--cached")

    (cloud / "tracked").write_text("first\n")
    (cloud / "new file").write_bytes(b"\x00first\xff")
    (cloud / "script").write_text("#!/bin/sh\n")
    (cloud / "script").chmod(0o755)
    (cloud / "cloud-link").symlink_to("tracked")
    first = apply_cloud_edit(repo, base, _cumulative_response(cloud, base))
    assert first.tree == _git(cloud, "write-tree").strip()
    assert (repo / "tracked").read_text() == "first\n"
    assert (repo / "new file").read_bytes() == b"\x00first\xff"
    assert (repo / "script").stat().st_mode & 0o111
    assert (repo / "cloud-link").readlink() == Path("tracked")

    (cloud / "tracked").write_text("second\n")
    (cloud / "new file").write_bytes(b"\x00second\xfe")
    (cloud / "script").rename(cloud / "renamed script")
    (cloud / "renamed script").chmod(0o644)
    (cloud / "cloud-link").unlink()
    (cloud / "cloud-link").symlink_to("other")
    second = apply_cloud_edit(repo, base, _cumulative_response(cloud, base), previous_tree=first.tree)
    assert second.tree == _git(cloud, "write-tree").strip()
    assert (repo / "tracked").read_text() == "second\n"
    assert (repo / "new file").read_bytes() == b"\x00second\xfe"
    assert not (repo / "script").exists()
    assert not ((repo / "renamed script").stat().st_mode & 0o111)
    assert (repo / "cloud-link").readlink() == Path("other")

    (cloud / "tracked").write_text("before\n")
    (cloud / "new file").unlink()
    third = apply_cloud_edit(repo, base, _cumulative_response(cloud, base), previous_tree=second.tree)
    assert third.tree == _git(cloud, "write-tree").strip()
    assert (repo / "tracked").read_text() == "before\n"
    assert not (repo / "new file").exists()
    assert (repo / "other").read_text() == "caller staged and unstaged\n"
    assert (repo / "unrelated local").read_text() == "keep this\n"
    assert (repo / ".git/index").read_bytes() == index
    assert _git(repo, "diff", "--cached") == staged
    assert _git(repo, "rev-parse", "HEAD").strip() == base


def test_identical_cumulative_result_is_noop_and_empty_result_reverts_all(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    response = _response(base, _patch(repo))
    (repo / "unrelated local").write_text("keep this\n")
    index = (repo / ".git/index").read_bytes()
    first = apply_cloud_edit(repo, base, response)
    second = apply_cloud_edit(repo, base, response, previous_tree=first.tree)
    assert second == first
    assert (repo / "tracked").read_text() == "after\n"
    assert (repo / "new file").read_bytes() == b"\x00binary\xff"

    reverted = apply_cloud_edit(repo, base, _response(base, ""), previous_tree=second.tree)
    assert reverted.tree == _git(repo, "rev-parse", "HEAD^{tree}").strip()
    assert (repo / "tracked").read_text() == "before\n"
    assert not (repo / "new file").exists()
    assert (repo / "unrelated local").read_text() == "keep this\n"
    assert (repo / ".git/index").read_bytes() == index
    assert _git(repo, "rev-parse", "HEAD").strip() == base
    assert apply_cloud_edit(repo, base, _response(base, ""), previous_tree=reverted.tree) == reverted


def test_cannot_fix_preserves_previous_cloud_tree(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    first = apply_cloud_edit(repo, base, _response(base, _patch(repo)))
    index = (repo / ".git/index").read_bytes()
    result = apply_cloud_edit(repo, base, "CANNOT_FIX", previous_tree=first.tree)
    assert result.summary == "CANNOT_FIX"
    assert result.tree == first.tree
    assert (repo / "tracked").read_text() == "after\n"
    assert (repo / "new file").read_bytes() == b"\x00binary\xff"
    assert (repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize("kind", ["content", "mode", "symlink", "missing", "staged", "new-untracked"])
def test_resumed_conflict_rejects_every_file_before_applying_delta(repo: Path, cloud: Path, kind: str) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    (cloud / "tracked").write_text("first\n")
    first = apply_cloud_edit(repo, base, _cumulative_response(cloud, base))
    (cloud / "tracked").write_text("second\n")
    (cloud / "second addition").write_text("cloud owns this\n")
    response = _cumulative_response(cloud, base)
    if kind == "content":
        (repo / "tracked").write_text("local changed this\n")
    elif kind == "mode":
        (repo / "tracked").chmod(0o755)
    elif kind == "symlink":
        (repo / "tracked").unlink()
        (repo / "tracked").symlink_to("other")
    elif kind == "missing":
        (repo / "tracked").unlink()
    elif kind == "staged":
        _git(repo, "add", "tracked")
    elif kind == "new-untracked":
        (repo / "second addition").write_text("owned by caller\n")
    status = _git(repo, "status", "--porcelain")
    diff = _git(repo, "diff", "--binary")
    index = (repo / ".git/index").read_bytes()
    with pytest.raises(WorkspaceHandoffError, match="overlaps"):
        apply_cloud_edit(repo, base, response, previous_tree=first.tree)
    assert (repo / ".git/index").read_bytes() == index
    assert _git(repo, "status", "--porcelain") == status
    assert _git(repo, "diff", "--binary") == diff
    if kind == "new-untracked":
        assert (repo / "second addition").read_text() == "owned by caller\n"
    else:
        assert not (repo / "second addition").exists()


def test_unchanged_cumulative_result_does_not_adopt_private_drift(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    response = _response(base, _patch(repo))
    first = apply_cloud_edit(repo, base, response)
    (repo / "tracked").write_text("unaccepted private change\n")
    with pytest.raises(WorkspaceHandoffError, match="overlaps"):
        apply_cloud_edit(repo, base, response, previous_tree=first.tree)
    assert (repo / "tracked").read_text() == "unaccepted private change\n"
    assert (repo / "new file").read_bytes() == b"\x00binary\xff"


def test_cumulative_ignore_change_cannot_hide_previous_addition(repo: Path, cloud: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    (cloud / "accepted addition").write_text("accepted\n")
    first = apply_cloud_edit(repo, base, _cumulative_response(cloud, base))
    (cloud / ".gitignore").write_text("accepted addition\n")
    response = _cumulative_response(cloud, base)
    index = (repo / ".git/index").read_bytes()
    with pytest.raises(WorkspaceHandoffError, match="hides additions"):
        apply_cloud_edit(repo, base, response, previous_tree=first.tree)
    assert (repo / "accepted addition").read_text() == "accepted\n"
    assert not (repo / ".gitignore").exists()
    assert (repo / ".git/index").read_bytes() == index
    assert _git(repo, "ls-files", "--others", "--exclude-standard").splitlines() == ["accepted addition"]


@pytest.mark.parametrize("previous_tree", ["HEAD", "--all", "f" * 40])
def test_invalid_previous_tree_cannot_write(repo: Path, previous_tree: str) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    response = _response(base, _patch(repo))
    with pytest.raises(WorkspaceHandoffError):
        apply_cloud_edit(repo, base, response, previous_tree=previous_tree)
    assert (repo / "tracked").read_text() == "before\n"
    assert not (repo / "new file").exists()
    assert not _git(repo, "status", "--porcelain")


@pytest.mark.parametrize("initial_kind", ["file", "symlink"])
def test_cumulative_file_directory_transitions_preserve_the_real_index(repo: Path, cloud: Path, initial_kind: str) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    initial = cloud / "shape"
    if initial_kind == "file":
        initial.write_text("first\n")
    else:
        initial.symlink_to("tracked")
    first = apply_cloud_edit(repo, base, _cumulative_response(cloud, base))
    index = (repo / ".git/index").read_bytes()

    initial.unlink()
    initial.mkdir()
    (initial / "nested").write_text("inside\n")
    second = apply_cloud_edit(repo, base, _cumulative_response(cloud, base), previous_tree=first.tree)
    assert (repo / "shape/nested").read_text() == "inside\n"

    (initial / "nested").unlink()
    initial.rmdir()
    initial.write_text("last\n")
    third = apply_cloud_edit(repo, base, _cumulative_response(cloud, base), previous_tree=second.tree)
    assert third.tree == _git(cloud, "write-tree").strip()
    assert (repo / "shape").read_text() == "last\n"
    assert (repo / ".git/index").read_bytes() == index
    assert _git(repo, "rev-parse", "HEAD").strip() == base
