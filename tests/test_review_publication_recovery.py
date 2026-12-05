"""A new controller must not publish edits left by an older editable reviewer."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from auto_coder import local_review_repair
from auto_coder.editable_review import published_review_correction_for_head, resume_pending_review_publication
from auto_coder.local_review_repair import LocalReviewRepairStore, execute_local_review_repair, recover_confirmed_local_review_repair
from tests.test_editable_review import repository  # noqa: F401
from tests.test_editable_review import _git, _request

pytestmark = pytest.mark.usefixtures("_use_custom_subprocess_mock")


def _resume(root, store):
    return resume_pending_review_publication(repository="owner/repo", pr_number=42, root=str(root), store=store)


def _forbid_writes(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("legacy reviewer output reached a Git commit or push")

    monkeypatch.setattr(local_review_repair, "git_push", forbidden)
    monkeypatch.setattr(local_review_repair, "git_commit_with_retry", forbidden)


@pytest.fixture
def legacy(repository, tmp_path):
    root, remote, head = repository
    request = replace(_request(head), expected_push_url=str(remote))
    store = LocalReviewRepairStore(tmp_path / "legacy.sqlite3")
    claim = store.admit(request)
    assert claim.admitted
    return root, remote, request, store, claim


def _pending(legacy, send_state):
    root, _remote, request, store, claim = legacy
    (root / "source.py").write_text("value = 'old reviewer patch'\n", encoding="utf-8")
    _git(root, "commit", "-am", "Legacy reviewer correction")
    candidate = _git(root, "rev-parse", "HEAD")
    assert store.transition(request, claim, "publication_pending", result_sha=candidate)
    # Recreate attempts from before the reviewer publication policy changed.
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE local_review_repair_attempts SET publication_send_state=? WHERE attempt_id=?", (send_state, request.attempt_id))
    return candidate


def test_new_reviewer_output_is_refused_even_with_valid_blocking_evidence(repository, tmp_path, monkeypatch):
    root, remote, head = repository
    request = _request(head)
    store = LocalReviewRepairStore(tmp_path / "new.sqlite3")
    _forbid_writes(monkeypatch)
    outcome = execute_local_review_repair(request, store=store, executor=lambda *_: pytest.fail("copied reviewer output"), root=root)
    assert outcome.phase == "not_admitted" and not outcome.executed
    assert store.get(request) is None
    assert _git(remote, "rev-parse", "refs/heads/review-head") == head


@pytest.mark.parametrize("phase", ["indeterminate", "publication_pending"])
def test_restart_retires_unsent_output_and_releases_implementer(legacy, monkeypatch, phase):
    root, remote, request, store, claim = legacy
    if phase == "publication_pending":
        _pending(legacy, "not_entered")
    else:
        assert store.transition(request, claim, phase, reason="Author identity unknown", workspace_path=str(root))
    _forbid_writes(monkeypatch)
    before = store.get(request)
    restarted = LocalReviewRepairStore(store.path)
    result = resume_pending_review_publication(repository=request.repository, pr_number=42, root=lambda: pytest.fail("unsent retirement needs no checkout"), store=restarted)
    assert result.phase == "review_output_retired" and not result.published
    retired = store.get(request)
    assert retired == replace(before, phase="review_output_retired", updated_at=retired.updated_at)
    assert not store.transition(request, claim, "publication_pending", result_sha="0" * 40)
    assert _resume(root, LocalReviewRepairStore(store.path)) is None
    assert restarted.admit(replace(request, feedback_identities=("review-thread:123",))).admitted
    assert _git(remote, "rev-parse", "refs/heads/review-head") == request.head_sha


@pytest.mark.parametrize("state", ["entered", "unknown"])
def test_entered_or_legacy_unknown_push_only_observes_original_branch(legacy, monkeypatch, state):
    root, remote, request, store, _claim = legacy
    candidate = _pending(legacy, state)
    _forbid_writes(monkeypatch)
    restarted = LocalReviewRepairStore(store.path)
    other_request = replace(request, head_ref="different-branch", feedback_identities=("review-thread:123",))
    _git(root, "push", "origin", f"{candidate}:refs/heads/different-branch")
    allowance = MagicMock()
    result = execute_local_review_repair(other_request, store=restarted, root=root, allowance_authority=allowance)
    assert result.phase == "publication_pending" and not result.published
    assert _git(remote, "rev-parse", "refs/heads/review-head") == request.head_sha
    assert _resume(root, restarted).phase == "publication_pending"
    # A lost response from the old sender can become visible on a later poll.
    _git(root, "push", "origin", f"{candidate}:refs/heads/review-head")
    result = execute_local_review_repair(other_request, store=restarted, root=root, allowance_authority=allowance)
    assert result.phase == "publication_pending" and not result.published
    result = _resume(root, restarted)
    assert result.phase == "awaiting_validation" and result.published
    allowance.mark_completion.assert_not_called()
    assert published_review_correction_for_head(repository=request.repository, pr_number=42, head_ref=request.head_ref, head_sha=candidate, root=str(root), store=store).result_sha == candidate
    assert _resume(root, restarted) is None


def test_ordinary_repair_cannot_send_old_unsent_reviewer_candidate(legacy, monkeypatch):
    root, remote, request, store, _claim = legacy
    _pending(legacy, "not_entered")
    _forbid_writes(monkeypatch)
    implementer = replace(request, feedback_identities=("review-thread:123",))
    outcome = execute_local_review_repair(implementer, store=store, root=root)
    assert outcome.phase == "publication_pending" and not outcome.published
    assert _resume(root, store).phase == "review_output_retired"
    assert _git(remote, "rev-parse", "refs/heads/review-head") == request.head_sha


def test_pending_owner_cannot_be_retired_after_send_entry_changes(legacy):
    _root, _remote, request, store, _claim = legacy
    _pending(legacy, "not_entered")
    before = store.get(request)
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE local_review_repair_attempts SET publication_send_state='entered' WHERE attempt_id=?", (request.attempt_id,))
    assert not store.retire_unsent_review_output(request, before)
    assert store.get(request).phase == "publication_pending"


def test_unsettled_review_cannot_be_committed_by_backend_recovery(legacy, monkeypatch):
    root, remote, request, store, claim = legacy
    assert store.transition(request, claim, "executing", workspace_path=str(root))
    assert store.mark_invocation_entered(request, claim)
    (root / "source.py").write_text("value = 2\n", encoding="utf-8")
    _forbid_writes(monkeypatch)
    before = store.get(request)
    result = recover_confirmed_local_review_repair(request, "correction complete", store=store, allowance_authority=MagicMock())
    assert result.phase == "not_admitted"
    assert _resume(root, store).phase == "indeterminate"
    assert store.get(request) == before
    assert _git(remote, "rev-parse", "refs/heads/review-head") == request.head_sha


def test_implementer_can_publish_own_fix(repository, tmp_path):
    root, remote, head = repository
    request = replace(_request(head), feedback_identities=("review-thread:123",), review_correction_basis_json="")
    store = LocalReviewRepairStore(tmp_path / "implementation.sqlite3")

    def executor(_request, workspace):
        Path(workspace, "source.py").write_text("value = 2\n", encoding="utf-8")
        return "Corrected the reported finding."

    result = execute_local_review_repair(request, store=store, executor=executor, root=root)
    assert result.phase == "awaiting_validation" and result.published
    assert _git(remote, "show", "refs/heads/review-head:source.py") == "value = 2"


@pytest.mark.parametrize("evidence", ["settled", "changed-after-failure", "candidate-in-reflog", "unavailable", "push-started"])
def test_unmarked_indeterminate_requires_positive_pre_push_proof(legacy, tmp_path, monkeypatch, evidence):
    root, remote, request, store, claim = legacy
    workspace = tmp_path / "auto_coder_review_42_legacy"
    _git(root, "worktree", "add", "--detach", str(workspace), request.head_sha)
    assert store.transition(request, claim, "executing", workspace_path=str(workspace))
    assert store.mark_invocation_entered(request, claim)
    (workspace / "source.py").write_text("value = 'old edit'\n", encoding="utf-8")
    _git(workspace, "add", "source.py")
    if evidence == "candidate-in-reflog":
        _git(workspace, "commit", "-m", "Temporary old candidate")
        _git(workspace, "reset", "--soft", request.head_sha)
    assert store.transition(request, claim, "indeterminate", reason="old commit failure", workspace_path=str(workspace))
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE local_review_repair_attempts SET publication_send_state='unknown', publication_started=? WHERE attempt_id=?", (int(evidence == "push-started"), request.attempt_id))
    if evidence == "changed-after-failure":
        (workspace / "source.py").write_text("value = 3\n", encoding="utf-8")
    if evidence == "unavailable":
        _git(root, "worktree", "remove", "--force", str(workspace))

    before = store.get(request)
    _forbid_writes(monkeypatch)
    outcome = _resume(root, LocalReviewRepairStore(store.path))
    if evidence == "settled":
        assert outcome.phase == "review_output_retired"
        assert _resume(root, store) is None
    else:
        assert outcome.phase == "indeterminate"
        assert store.get(request) == before
    assert not outcome.published
    assert _git(remote, "rev-parse", "refs/heads/review-head") == request.head_sha


def test_dead_unmarked_reviewer_with_missing_workspace_stays_unresolved(legacy, monkeypatch):
    root, remote, request, store, _claim = legacy
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE local_review_repair_attempts SET publication_send_state='unknown' WHERE attempt_id=?", (request.attempt_id,))
    monkeypatch.setattr(local_review_repair, "process_is_dead", lambda *_: True)
    _forbid_writes(monkeypatch)
    before = store.get(request)
    assert _resume(root, store).phase == "indeterminate"
    assert store.get(request) == replace(before, phase="indeterminate")
    assert _git(remote, "rev-parse", "refs/heads/review-head") == request.head_sha
