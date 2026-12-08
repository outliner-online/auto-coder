"""Scheduler claims and received-parent intake waits have separate authority."""

import asyncio
import time
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import Candidate, CandidateProcessingResult, ExplicitTargetOutcome
from auto_coder.automation_engine import ISSUE_PARENT_RECONCILIATION_EFFECT, ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE, _issue_content_revision, _IssueProcessingStageHandler
from auto_coder.github_pending_work import PendingReason, PendingWorkScheduler, PendingWorkStore, StageOutcome, WorkIdentity
from auto_coder.util.github_request_outcome import GitHubApiOutcome
from tests.test_pending_work_resumption import _admitted_issue_engine, _github_error


def _parent_wait_engine(tmp_path, monkeypatch):
    issue = {"number": 7, "title": "Fresh Issue", "body": "## Requirements\nREQ-001: Preserve behavior.", "labels": [{"name": "review-ready"}], "state": "open", "user": {"id": 1}}
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    native = "https://api.github.com/repos/owner/repo"
    issue.update(id=70, url=f"{native}/issues/7", repository_url=native, created_at="2025-01-01T00:00:00Z", updated_at="2025-01-01T00:00:00Z", user={"id": 1, "login": "owner", "type": "User"})
    engine.github.get_issue_dispatch_snapshot_strict.return_value = dict(issue)
    engine.github.get_issue_timeline_strict = MagicMock(return_value=[])
    engine._is_issue_author_allowed = MagicMock(return_value=False)
    error = _github_error(GitHubApiOutcome.PRIMARY_THROTTLED, retry_after=60)
    result = engine._defer_wrapped_reconciliation("owner/repo", 7, issue, error, CandidateProcessingResult(type="issue", number=7))
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    retained = store.get(identity)
    assert retained.reason is PendingReason.THROTTLED
    assert retained.unfinished_effects == (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE, ISSUE_PARENT_RECONCILIATION_EFFECT)
    return engine, store, issue, retained


@pytest.mark.parametrize("recover", [False, True], ids=["due-clock", "interrupted-recovery"])
def test_admitted_parent_wait_survives_store_reopen_and_distinct_wall_clock(tmp_path, monkeypatch, recover):
    engine, store, issue, retained = _parent_wait_engine(tmp_path, monkeypatch)
    # Reopen the durable store without changing wall time or deadline. The
    # scheduler alone owns due selection, including after restart.
    reopened = PendingWorkStore(store.db_path)
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repo: reopened.scoped(repo))
    scheduler = PendingWorkScheduler(reopened, repository="owner/repo", clock=lambda: retained.not_before + 1)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    engine.pending_work_scheduler = scheduler
    if recover:
        reopened.mark_running(retained.identity)
    assert retained.not_before > time.time()
    assert engine._future_issue_admission_deferral("owner/repo", 7).identity == retained.identity

    async def resume():
        if recover:
            await scheduler._recover_interrupted()
        else:
            await scheduler._dispatch_due()
        await asyncio.gather(*tuple(scheduler._tasks))

    with patch.object(engine, "_process_single_candidate_reserved") as implementation:
        asyncio.run(resume())
    assert engine.github.get_issue_dispatch_snapshot_strict.call_count > 1
    assert reopened.get(retained.identity) is None
    implementation.assert_not_called()


@pytest.mark.parametrize("origin", ["worker", "capacity-refill-intake", "issue-pending-work-resumption"])
def test_parent_wait_blocks_unclaimed_intake_even_with_resumption_origin(tmp_path, monkeypatch, origin):
    engine, store, issue, retained = _parent_wait_engine(tmp_path, monkeypatch)
    with patch.object(engine, "_process_single_candidate_reserved") as implementation:
        result = engine._process_single_candidate_unified("owner/repo", Candidate("issue", issue, 0), engine.config, origin=origin)
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    engine.github.get_issue_dispatch_snapshot_strict.assert_not_called()
    assert store.get(retained.identity) == retained
    implementation.assert_not_called()


def test_generic_throttle_is_not_a_parent_intake_wait(tmp_path, monkeypatch):
    issue = {"number": 7, "title": "Ordinary Issue", "body": "", "labels": [], "state": "open", "user": {"id": 1}}
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    native = "https://api.github.com/repos/owner/repo"
    issue.update(id=70, url=f"{native}/issues/7", repository_url=native, created_at="2025-01-01T00:00:00Z", updated_at="2025-01-01T00:00:00Z", user={"id": 1, "login": "owner", "type": "User"})
    engine.github.get_issue_dispatch_snapshot_strict.return_value = dict(issue)
    engine.github.get_issue_timeline_strict = MagicMock(return_value=[])
    engine._is_issue_author_allowed = MagicMock(return_value=False)
    engine._defer_issue_evaluation("owner/repo", 7, issue, _github_error(GitHubApiOutcome.PRIMARY_THROTTLED, retry_after=60), CandidateProcessingResult(type="issue", number=7))
    retained = store.all_pending()[0]
    assert ISSUE_PARENT_RECONCILIATION_EFFECT not in retained.unfinished_effects
    assert engine._future_issue_admission_deferral("owner/repo", 7) is None
    with patch.object(engine, "_process_single_candidate_reserved") as implementation:
        result = engine._process_single_candidate_unified("owner/repo", Candidate("issue", issue, 0), engine.config, origin="worker")
    assert result.target_outcome is ExplicitTargetOutcome.BLOCKED
    assert engine.github.get_issue_dispatch_snapshot_strict.call_count > 0
    assert store.get(retained.identity) == retained
    implementation.assert_not_called()


def test_claim_does_not_cover_other_targets_or_a_newer_wait_and_does_not_leak(tmp_path, monkeypatch):
    engine, store, issue, retained = _parent_wait_engine(tmp_path, monkeypatch)
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repo: store.scoped(repo))
    error = _github_error(GitHubApiOutcome.PRIMARY_THROTTLED, retry_after=60)
    other = WorkIdentity("owner/repo", "issue:8", ISSUE_PROCESSING_STAGE, "other")
    foreign = WorkIdentity("another/repo", "issue:7", ISSUE_PROCESSING_STAGE, retained.identity.revision)
    for identity in (other, foreign):
        store.defer(identity, error, retained.unfinished_effects, governor_deadline=retained.not_before + 100)
    renewed = []

    class Handler:
        def dispatch(self, obligation):
            assert engine._future_issue_admission_deferral("owner/repo", 7) is None
            assert engine._future_issue_admission_deferral("owner/repo", 8).identity == other
            assert engine._future_issue_admission_deferral("another/repo", 7).identity == foreign
            renewed.append(store.defer(obligation.identity, error, obligation.unfinished_effects, governor_deadline=obligation.not_before + 200))
            assert engine._future_issue_admission_deferral("owner/repo", 7) == renewed[0]
            return StageOutcome()

    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: retained.not_before + 1)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, Handler())

    async def resume():
        await scheduler._dispatch_due()
        await asyncio.gather(*tuple(scheduler._tasks))

    asyncio.run(resume())
    assert len(renewed) == 1
    assert engine._future_issue_admission_deferral("owner/repo", 7) == renewed[0]
    assert store.get(other).throttle_attempts == store.get(foreign).throttle_attempts == 1
