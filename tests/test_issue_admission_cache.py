"""Negative admission caching and webhook-driven refresh regressions."""

import asyncio
from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, CandidateProcessingResult, ExplicitTargetOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.issue_admission_cache import IssueAdmissionCache
from auto_coder.reissue_required_store import ReissueRequiredStore
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.webhook_server import process_github_payload


def issue(number=2000, body="Parent-Issue: #1999", updated_at="2026-09-12T08:00:00Z"):
    return {"number": number, "title": "Child", "body": body, "state": "open", "updated_at": updated_at, "labels": [{"name": "implementation-ready"}]}


def blocked():
    return CandidateProcessingResult(type="issue", number=2000, target_outcome=ExplicitTargetOutcome.BLOCKED, error="Invalid contract", blocked_cacheable=True)


def mark_parent():
    store = ReissueRequiredStore("owner/repo")
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.mark(1999)


def test_negative_cache_copies_results_and_never_authorizes():
    cache = IssueAdmissionCache()
    result = blocked()
    cache.remember("owner/repo", 2000, "policy", 0, result)
    result.actions.append("mutated")
    assert cache.get("owner/repo", 2000, "policy").actions == []
    assert cache.get("other/repo", 2000, "policy") is None
    assert cache.get("owner/repo", 2000, "changed-policy") is None
    for outcome in (ExplicitTargetOutcome.DEFERRED, ExplicitTargetOutcome.SKIPPED):
        result.number = 2001
        result.target_outcome = outcome
        cache.remember("owner/repo", 2001, "policy", 0, result)
        assert cache.get("owner/repo", 2001, "policy") is None
    result.target_outcome = ExplicitTargetOutcome.BLOCKED
    result.number = 2002
    result.blocked_cacheable = False
    cache.remember("owner/repo", 2002, "policy", 0, result)
    assert cache.get("owner/repo", 2002, "policy") is None


def test_invalidation_fences_inflight_result_and_expires_parent_observation():
    cache = IssueAdmissionCache()
    cache.observe("owner/repo", issue())
    epoch = cache.epoch("owner/repo")
    cache.invalidate("owner/repo")
    cache.remember("owner/repo", 2000, "policy", epoch, blocked())
    assert cache.get("owner/repo", 2000, "policy") is None
    assert cache.snapshot("owner/repo", 2000) is None
    assert cache.observe("owner/repo", issue()) is False
    assert cache.snapshot("owner/repo", 2000) is None


def test_observations_and_blocks_expire_without_webhooks(monkeypatch):
    monkeypatch.setattr("auto_coder.issue_admission_cache.time.monotonic", lambda: 10.0)
    cache = IssueAdmissionCache()
    cache.observe("owner/repo", issue())
    cache.remember("owner/repo", 2000, "policy", 0, blocked())
    monkeypatch.setattr("auto_coder.issue_admission_cache.time.monotonic", lambda: 310.0)
    cache.observe("owner/repo", issue())
    assert cache.snapshot("owner/repo", 2000) is None
    assert cache.get("owner/repo", 2000, "policy") is None
    cache.observe("owner/repo", issue(), authoritative=True)
    assert cache.snapshot("owner/repo", 2000)["body"] == "Parent-Issue: #1999"


def test_auxiliary_webhook_and_candidate_fields_do_not_invalidate_refusal():
    cache = IssueAdmissionCache()
    cache.observe("owner/repo", issue())
    cache.remember("owner/repo", 2000, "policy", 0, blocked())
    cache.observe("owner/repo", {**issue(), "html_url": "https://github.com/owner/repo/issues/2000"})
    cache.observe("owner/repo", {**issue(), "labels": ["implementation-ready"]})
    assert cache.get("owner/repo", 2000, "policy").error == "Invalid contract"


def test_equal_timestamp_conflicts_require_authoritative_refresh():
    cache = IssueAdmissionCache()
    cache.observe("owner/repo", issue())
    changed = issue(body="No parent declaration")
    assert cache.observe("owner/repo", changed) is False
    assert cache.snapshot("owner/repo", 2000) is None
    assert cache.observe("owner/repo", changed) is False
    assert cache.observe("owner/repo", changed, authoritative=True) is True
    assert cache.snapshot("owner/repo", 2000)["body"] == "No parent declaration"


def test_retained_parent_refusal_does_not_prevent_native_intake():
    github = MagicMock(spec=GitHubClient)
    config = AutomationConfig(repo_name="owner/repo")
    engine = AutomationEngine(github, config)
    mark_parent()
    result = engine._process_single_candidate_unified("owner/repo", Candidate(type="issue", data=issue(), priority=0), config)
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert result.blocked_cacheable is False
    github.get_issue_dispatch_snapshot_strict.assert_called_with("owner/repo", 2000)
    assert engine.implementation_slots is None


@pytest.mark.parametrize("event_type,action", [("issues", "edited"), ("issues", "labeled"), ("issues", "closed"), ("sub_issues", "sub_issue_removed"), ("issue_dependencies", "blocked_by_removed")])
def test_webhook_invalidates_negative_results_for_related_issues(event_type, action):
    engine = AutomationEngine(MagicMock(spec=GitHubClient), AutomationConfig(repo_name="owner/repo"))
    cache = engine.issue_admission_cache
    cache.remember("owner/repo", 2000, "policy", 0, blocked())
    payload = {"repository": {"full_name": "owner/repo"}, "action": action, "issue": issue(1999), "changes": {"body": {"from": "old"}}}
    asyncio.run(process_github_payload(event_type, payload, engine, "owner/repo", "delivery"))
    assert cache.get("owner/repo", 2000, "policy") is None
    assert engine.github.mock_calls == []


def test_webhook_updates_body_and_does_not_restore_old_parent():
    engine = AutomationEngine(MagicMock(spec=GitHubClient), AutomationConfig(repo_name="owner/repo"))
    mark_parent()
    engine.issue_admission_cache.observe("owner/repo", issue())
    assert engine._cached_issue_refusal("owner/repo", 2000, engine.config) is None
    newer = issue(body="No parent declaration", updated_at="2026-09-12T09:00:00Z")
    payload = {"repository": {"full_name": "owner/repo"}, "action": "edited", "issue": newer, "changes": {"body": {"from": "Parent-Issue: #1999"}}}
    asyncio.run(process_github_payload("issues", payload, engine, "owner/repo", "newer"))
    assert engine.issue_admission_cache.snapshot("owner/repo", 2000)["body"] == "No parent declaration"
    assert engine._cached_issue_refusal("owner/repo", 2000, engine.config) is None
    payload["issue"] = issue()
    asyncio.run(process_github_payload("issues", payload, engine, "owner/repo", "older"))
    assert engine._cached_issue_refusal("owner/repo", 2000, engine.config) is None
    assert engine.github.mock_calls == []


class StandaloneGitHub:
    """In-memory external GitHub boundary for real admission-path tests."""

    def __init__(self):
        self.current = {**issue(body="## Objective\nPreserve the tested issue behavior.\n\n## Requirements\n- Missing a requirement ID"), "user": {"id": 1}}
        self.reads = 0
        self.comments = []

    def get_issue_dispatch_snapshot_strict(self, repository, number):
        self.reads += 1
        return deepcopy(self.current)

    def get_direct_sub_issues_strict(self, repository, number):
        self.reads += 1
        return []

    def get_parent_issue_details_strict(self, repository, number):
        self.reads += 1
        return None

    def get_issue_comments_strict(self, repository, number):
        self.reads += 1
        return deepcopy(self.comments)

    def add_comment_to_issue(self, repository, number, body):
        self.comments.append({"body": body})


def test_historical_refusal_does_not_authorize_or_block_a_new_native_observation():
    github = StandaloneGitHub()
    engine = AutomationEngine(github, AutomationConfig(repo_name="owner/repo"))
    engine.issue_admission_cache.remember("owner/repo", 2000, "legacy-policy", 0, blocked())
    candidate = Candidate(type="issue", data=deepcopy(github.current), priority=0)
    for _ in range(2):
        before = github.reads
        result = engine._process_single_candidate_unified("owner/repo", candidate, engine.config)
        assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
        assert github.reads > before
        assert not github.comments and engine.implementation_slots is None
    assert engine.issue_admission_cache.get("owner/repo", 2000, "legacy-policy") is not None


@pytest.mark.parametrize("cancel_initial_refusal", [False, True])
def test_initial_refusal_cancellation_scope_ends_before_closed_issue_cleanup(cancel_initial_refusal):
    from auto_coder.util.github_request_outcome import GitHubRequestContext, github_read_cancellation_requested

    engine = AutomationEngine(MagicMock(spec=GitHubClient), AutomationConfig(repo_name="owner/repo"))
    request = GitHubRequestContext("read", "read", "test", "https://api.github.com", "GET", "read", "/repos/owner/repo/issues/{id}", "owner/repo", "2000")
    closed = {**issue(body="No parent declaration"), "state": "closed"}
    cleanup = []

    def read(repository, number):
        assert (repository, number) == ("owner/repo", 2000)
        assert github_read_cancellation_requested(request) is False
        mark_parent()
        engine.issue_admission_cache.observe("owner/repo", issue())
        assert github_read_cancellation_requested(request) is False
        return closed

    def revoke(repository, number):
        assert engine._cached_issue_refusal(repository, number, engine.config) is None
        assert github_read_cancellation_requested(request) is False
        cleanup.append((repository, number))

    engine.github.get_issue_dispatch_snapshot_strict.side_effect = read
    engine.github.get_issue_details.return_value = closed
    engine._revoke_closed_issue_eligibility = revoke
    engine._is_issue_author_allowed = MagicMock(return_value=True)
    candidate = engine._create_candidate_from_single("owner/repo", "issue", 2000, True, cancel_initial_refusal)
    assert candidate is not None
    assert candidate.data == closed
    assert cleanup == [("owner/repo", 2000)]
    assert github_read_cancellation_requested(request) is False
