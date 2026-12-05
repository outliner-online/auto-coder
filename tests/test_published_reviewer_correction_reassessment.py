"""Published reviewer corrections admit review without clearing ordinary threads."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from auto_coder import local_review_repair, pr_processor
from auto_coder.adversarial_validator import adversarial_validation_comment_marker
from auto_coder.execution_trace import get_trace_collector
from auto_coder.pr_processor import CloudReviewRepairResult, CodexReviewState
from auto_coder.util.gh_cache import ReviewThread, ReviewThreadComment
from tests.test_editable_pr_review_flow import audit_store  # noqa: F401
from tests.test_editable_pr_review_flow import flow  # noqa: F401
from tests.test_editable_pr_review_flow import (
    PASS_PAYLOAD,
    PR_NUMBER,
    REPO_NAME,
    _caller_snapshot,
    _git,
)

pytestmark = pytest.mark.parametrize("flow", ["defective"], indirect=True)


def _previously_published_correction(flow):
    """Seed the on-disk and remote state left by a worker before the upgrade."""
    from auto_coder.review_correction_policy import ReviewCorrectionBasis, ReviewCorrectionBlocker

    checkout = flow.remote.parent / "historical-publisher"
    _git(["clone", "--branch", "feature-branch", str(flow.remote), str(checkout)], flow.remote.parent)
    _git(["config", "user.name", "Historical Controller"], checkout)
    _git(["config", "user.email", "historical@example.com"], checkout)
    (checkout / "sample.py").write_text('def greet():\n    return "hello"\n', encoding="utf-8")
    _git(["add", "sample.py"], checkout)
    _git(["commit", "-m", f"Retain reviewer corrections for PR #{PR_NUMBER}"], checkout)
    candidate = _git(["rev-parse", "HEAD"], checkout)
    _git(["push", "origin", "HEAD:refs/heads/feature-branch"], checkout)

    blocker = ReviewCorrectionBlocker(
        requirement_ids=("#99/REQ-001",),
        requirement_texts=("greet() returns the string hello.",),
        boundary="sample.py:greet",
        evidence="greet() returned incorrect at the admitted revision.",
        counterexample="Call greet().",
        required_behavior="hello",
        actual_behavior="incorrect",
        regression="Call greet() and check the return value.",
    )
    basis = ReviewCorrectionBasis(flow.initial_head, "original contract", "NEEDS_FIX", (blocker,))
    request = local_review_repair.LocalReviewRepairRequest(
        REPO_NAME,
        PR_NUMBER,
        REPO_NAME,
        "feature-branch",
        flow.initial_head,
        ("review-output:ordinary:previous-worker",),
        "",
        expected_push_url=str(flow.remote),
        review_correction_basis_json=basis.to_json(),
    )
    store = local_review_repair.LocalReviewRepairStore(local_review_repair.local_review_repair_db_path(REPO_NAME))
    claim = store.admit(request)
    assert store.transition(request, claim, "awaiting_validation", result_sha=candidate)
    flow.reviewer._responses = [PASS_PAYLOAD]
    return candidate


def _ordinary_thread():
    return ReviewThread(
        id="PRRT_external_greeting",
        comments=[
            ReviewThreadComment(database_id=101, body="The greeting must return hello.", author_login="external-reviewer", author_id=812),
            ReviewThreadComment(database_id=102, body="The implementation has been updated.", author_login="accepted-author", author_id=813),
        ],
    )


def _wait_with_ordinary_thread(flow, monkeypatch, *, delivered=False, no_pending_feedback=True):
    thread = _ordinary_thread()
    read_threads = Mock(return_value=[thread])
    # Expose a real API method so production classification consumes the full discussion.
    monkeypatch.setattr(type(flow.client), "get_pr_review_threads_strict", read_threads, raising=False)
    monkeypatch.setattr(pr_processor, "has_unresolved_review_threads", lambda *args, **kwargs: True)
    result = CloudReviewRepairResult(
        ["Previously observed ordinary feedback remains unresolved."],
        delivered=delivered,
        deferred=not delivered,
        diagnostic_reason="unclassified_same_author_reply",
    )
    result.no_pending_feedback = no_pending_feedback
    delegate = Mock(return_value=result)
    monkeypatch.setattr(pr_processor, "_delegate_cloud_review_thread_repair", delegate)
    push = Mock(wraps=local_review_repair.git_push)
    monkeypatch.setattr(local_review_repair, "git_push", push)
    state = pr_processor._get_claimed_review_thread_state(flow.client, REPO_NAME, PR_NUMBER, config=flow.config)
    assert state.blocking_unresolved == (thread,)
    assert state.claimed == ()
    return thread, read_threads, delegate, push


def _advance_branch(flow, tmp_path: Path, *, unrelated=False):
    checkout = tmp_path / "formatter"
    _git(["clone", "--branch", "feature-branch", str(flow.remote), str(checkout)], tmp_path)
    _git(["config", "user.name", "Formatter"], checkout)
    _git(["config", "user.email", "formatter@example.com"], checkout)
    if unrelated:
        _git(["checkout", "--detach", flow.initial_head], checkout)
    (checkout / "formatting.txt").write_text("Formatter output.\n", encoding="utf-8")
    _git(["add", "formatting.txt"], checkout)
    _git(["commit", "-m", "Apply formatting"], checkout)
    head = _git(["rev-parse", "HEAD"], checkout)
    _git(["push", "--force", "origin", "HEAD:refs/heads/feature-branch"], checkout)
    return head


def _reassessment_events(after_sequence):
    return [event for event in get_trace_collector().get_snapshot(repository=REPO_NAME, item_type="pr", item_number=PR_NUMBER).events if event.sequence > after_sequence and (event.facts or {}).get("effect") == "published-reviewer-correction-reassessment"]


@pytest.mark.parametrize("formatter_descendant", [False, True])
def test_published_correction_admits_fresh_review_but_preserves_ordinary_blockers(flow, monkeypatch, tmp_path, formatter_descendant):
    corrected_head = _previously_published_correction(flow)
    current_head = _advance_branch(flow, tmp_path) if formatter_descendant else corrected_head
    if formatter_descendant:
        assert _git(["rev-parse", f"{current_head}^"], flow.remote) == corrected_head
    thread, _read_threads, delegate, push = _wait_with_ordinary_thread(flow, monkeypatch)
    monkeypatch.setattr(pr_processor, "_get_codex_review_state", lambda *args: CodexReviewState(present=True, completed=True))
    before = _caller_snapshot(flow.repository)
    trace_start = get_trace_collector().get_snapshot().sequence_high_watermark

    actions = flow.run()

    assert flow.reviewer.calls == ["fresh"], actions
    assert [head for _, head, _ in flow.seen] == [current_head]
    assert flow.head() == current_head
    flow.publication.assert_called_once()
    assert flow.publication.call_args.args[3].result == "PASS"
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    assert thread.is_resolved is False
    assert _caller_snapshot(flow.repository) == before
    push.assert_not_called()
    delegate.assert_called_once()
    assert delegate.call_args.kwargs["unresolved_threads"] == (thread,)
    events = _reassessment_events(trace_start)
    assert len(events) == 1
    assert events[0].outcome == "deferred"
    assert events[0].facts["examined_head"] == current_head
    assert events[0].facts["blocking_thread_ids"] == [thread.id]
    from tests.test_dashboard_observability import _mounted_detail

    with patch("auto_coder.dashboard.ui") as mock_ui:
        diagram = _mounted_detail(mock_ui, "pr", PR_NUMBER)
    assert "review-thread gate" in diagram
    assert "outcome: deferred" in diagram
    rendered_rows = [row for call in mock_ui.table.call_args_list for row in call.kwargs.get("rows", [])]
    assert any("published-reviewer-correction-reassessment" in row.get("facts", "") and row["outcome"] == "deferred" for row in rendered_rows)


@pytest.mark.parametrize(("delivered", "no_pending_feedback"), [(True, True), (False, False)])
def test_new_or_unproven_feedback_prevents_correction_reassessment(flow, monkeypatch, delivered, no_pending_feedback):
    corrected_head = _previously_published_correction(flow)
    thread, _read_threads, delegate, push = _wait_with_ordinary_thread(flow, monkeypatch, delivered=delivered, no_pending_feedback=no_pending_feedback)
    trace_start = get_trace_collector().get_snapshot().sequence_high_watermark

    actions = flow.run()

    assert flow.reviewer.calls == [], actions
    assert flow.head() == corrected_head
    delegate.assert_called_once()
    flow.publication.assert_not_called()
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    assert thread.is_resolved is False
    push.assert_not_called()
    assert _reassessment_events(trace_start) == []


def test_saved_error_on_corrected_head_does_not_repeat_review(flow, monkeypatch):
    corrected_head = _previously_published_correction(flow)
    _thread, _read_threads, _delegate, push = _wait_with_ordinary_thread(flow, monkeypatch)
    flow.client.get_pr_reviews_strict.return_value = [
        {
            "id": 700,
            "user": {"login": "auto-coder-reviewer[bot]"},
            "commit_id": corrected_head,
            "state": "COMMENTED",
            "body": f"{adversarial_validation_comment_marker(corrected_head)}\n## Auto-Coder adversarial validation: ERROR\n\nReviewer execution was unavailable.",
        }
    ]
    trace_start = get_trace_collector().get_snapshot().sequence_high_watermark

    first = flow.run()
    second = flow.run()

    assert flow.reviewer.calls == [], (first, second)
    flow.publication.assert_not_called()
    flow.merge.assert_not_called()
    push.assert_not_called()
    assert _reassessment_events(trace_start) == []


def test_new_thread_feedback_after_codex_check_prevents_reassessment(flow, monkeypatch):
    _previously_published_correction(flow)
    original, read_threads, delegate, push = _wait_with_ordinary_thread(flow, monkeypatch)

    def completed_codex_review(*args):
        changed = _ordinary_thread()
        changed.comments.append(ReviewThreadComment(database_id=103, body="The empty greeting is still incorrect.", author_login="external-reviewer", author_id=812))
        read_threads.return_value = [changed]
        return CodexReviewState(present=True, completed=True)

    monkeypatch.setattr(pr_processor, "_get_codex_review_state", completed_codex_review)

    actions = flow.run()

    delegate.assert_called_once()
    assert flow.reviewer.calls == [], actions
    assert any("Codex review completed" in action and "validation not started" in action for action in actions)
    assert read_threads.return_value[0] != original
    flow.publication.assert_not_called()
    flow.merge.assert_not_called()
    flow.client.resolve_review_thread.assert_not_called()
    push.assert_not_called()


@pytest.mark.parametrize("target_change", ["branch", "lineage"])
def test_other_branch_or_unrelated_head_cannot_reuse_published_correction(flow, monkeypatch, tmp_path, target_change):
    corrected_head = _previously_published_correction(flow)
    if target_change == "branch":
        metadata = flow.metadata

        def renamed_metadata():
            current = metadata()
            current["head"]["ref"] = "different-branch"
            return current

        monkeypatch.setattr(flow, "metadata", renamed_metadata)
    else:
        current_head = _advance_branch(flow, tmp_path, unrelated=True)
        assert _git(["rev-parse", f"{current_head}^"], flow.remote) == flow.initial_head
        assert corrected_head != current_head
    _thread, _read_threads, delegate, push = _wait_with_ordinary_thread(flow, monkeypatch)
    trace_start = get_trace_collector().get_snapshot().sequence_high_watermark

    actions = flow.run()

    assert flow.reviewer.calls == [], actions
    delegate.assert_called_once()
    flow.publication.assert_not_called()
    flow.merge.assert_not_called()
    push.assert_not_called()
    assert _reassessment_events(trace_start) == []
