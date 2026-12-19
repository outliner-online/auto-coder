"""Real Git regressions for review workspace snapshots and retained evidence."""

import json
import subprocess
from pathlib import Path

import pytest

from auto_coder.editable_review import (
    ReviewChangesProduced,
    assert_review_workspace_unchanged,
    bind_editable_review,
    capture_review_workspace,
    editable_review_active,
    review_workspace_changed,
)
from auto_coder.local_review_repair import LocalReviewRepairRequest
from auto_coder.review_correction_policy import ReviewCorrectionBasis, ReviewCorrectionBlocker, validate_review_correction_basis_json
from auto_coder.worktree_utils import WorkspaceHandoffError

pytestmark = pytest.mark.usefixtures("_use_custom_subprocess_mock")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, Path, str]:
    root = tmp_path / "repository"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.name", "Review Test")
    _git(root, "config", "user.email", "review@example.com")
    (root / "source.py").write_text("value = 1\n", encoding="utf-8")
    (root / "removed.txt").write_text("old\n", encoding="utf-8")
    (root / ".gitignore").write_text("*.log\nbuild/\n", encoding="utf-8")
    (root / "coverage").mkdir()
    (root / "coverage" / "tracked.txt").write_text("tracked source\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "Initial source")
    head = _git(root, "rev-parse", "HEAD")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "origin", f"{head}:refs/heads/review-head")
    return root, remote, head


def _basis(head: str) -> ReviewCorrectionBasis:
    return ReviewCorrectionBasis(
        head,
        "requirements-snapshot-42",
        "NEEDS_FIX",
        (
            ReviewCorrectionBlocker(
                ("#42/REQ-001",),
                ("The exported value must equal 2.",),
                "source.py:value",
                "source.py:1 at the admitted head assigns value = 1.",
                "Import source.value at the admitted head; it equals 1.",
                "The exported value equals 2.",
                "The exported value equals 1.",
                "Import source.value and assert it equals 2.",
            ),
        ),
    )


def _request(head: str) -> LocalReviewRepairRequest:
    return LocalReviewRepairRequest("owner/repo", 42, "owner/repo", "review-head", head, ("review-output:ordinary:attempt-7",), "", review_correction_basis_json=_basis(head).to_json())


def test_guard_uses_final_source_contents_and_restores_binding(repository):
    root, _remote, head = repository
    snapshot = capture_review_workspace(str(root), head)
    assert editable_review_active() is False

    with bind_editable_review(snapshot):
        assert editable_review_active() is True
        assert_review_workspace_unchanged()
        (root / "source.py").write_text("value = 2\n", encoding="utf-8")
        assert _git(root, "rev-parse", "HEAD") == head
        with pytest.raises(ReviewChangesProduced) as changed:
            assert_review_workspace_unchanged()
        assert changed.value.snapshot is snapshot
        (root / "source.py").write_text("value = 1\n", encoding="utf-8")
        assert_review_workspace_unchanged()
    assert editable_review_active() is False


@pytest.mark.parametrize("multiple_destinations", [False, True])
def test_review_is_independent_of_configured_push_destinations(repository, tmp_path, multiple_destinations):
    root, remote, head = repository
    alternate = tmp_path / "other.git"
    _git(tmp_path, "clone", "--bare", str(remote), str(alternate))
    if multiple_destinations:
        _git(root, "config", "--add", "remote.origin.pushurl", str(remote))
    _git(root, "config", "--add", "remote.origin.pushurl", str(alternate))
    snapshot = capture_review_workspace(str(root), head)
    assert not review_workspace_changed(snapshot)
    assert _git(remote, "rev-parse", "refs/heads/review-head") == head
    assert _git(alternate, "rev-parse", "refs/heads/review-head") == head


def test_new_runtime_artifacts_do_not_become_source_but_tracked_reports_do(repository):
    root, _remote, head = repository
    snapshot = capture_review_workspace(str(root), head)
    for relative in ("coverage/new.json", "test-results/output.xml", ".agent-tmp/check.txt", "build/ignored.js", "runtime.log"):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("generated", encoding="utf-8")
    assert review_workspace_changed(snapshot) is False
    (root / "coverage" / "tracked.txt").write_text("changed tracked source\n", encoding="utf-8")
    assert review_workspace_changed(snapshot) is True


@pytest.mark.parametrize("change", ["dirty", "untracked", "index-only", "head"])
def test_snapshot_and_guard_refuse_unadmitted_source(repository, change):
    root, _remote, head = repository
    snapshot = capture_review_workspace(str(root), head)
    if change == "untracked":
        (root / "new.py").write_text("value = 1\n", encoding="utf-8")
    else:
        (root / "source.py").write_text("value = 2\n", encoding="utf-8")
        if change == "index-only":
            _git(root, "add", "source.py")
            (root / "source.py").write_text("value = 1\n", encoding="utf-8")
            assert review_workspace_changed(snapshot)
        if change == "head":
            _git(root, "add", "source.py")
            _git(root, "commit", "-m", "Moved controller head")
    with pytest.raises(WorkspaceHandoffError):
        capture_review_workspace(str(root), head)
    if change == "head":
        with pytest.raises(WorkspaceHandoffError):
            review_workspace_changed(snapshot)


@pytest.mark.parametrize("field", ["verdict", "kind", "requirement_ids", "evidence"])
def test_malformed_retained_basis_is_refused_without_an_exception(field):
    head = "a" * 40
    payload = json.loads(_basis(head).to_json())
    if field == "verdict":
        payload[field] = []
    else:
        payload["blockers"][0][field] = {"unexpected": True}

    assert validate_review_correction_basis_json(json.dumps(payload), head)
