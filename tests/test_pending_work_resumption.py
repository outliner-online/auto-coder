"""Issue #1922: resume deferred Issue/PR evaluation through current authoritative state.

These tests exercise the real production entrypoints (``AutomationEngine.
_process_single_candidate`` / ``_process_single_candidate_unified``) rather
than mocking them, per the issue's explicit warning that mocking the
top-level candidate-processing function would establish neither typed
propagation nor a successful production resumption. GitHub responses are
controlled through small scripted fakes that stand in for the GitHubClient
adapter methods (below the point where ``GitHubRequestError`` is raised),
not through a preselected processing result.
"""

from __future__ import annotations

import asyncio
import io
import threading
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, CandidateProcessingResult, ExplicitTargetOutcome
from auto_coder.automation_engine import (
    ISSUE_PROCESSING_REFRESH_EFFECT,
    ISSUE_PROCESSING_STAGE,
    STARTUP_RECONCILIATION_EFFECT,
    STARTUP_RECONCILIATION_STAGE,
    AutomationEngine,
    _issue_content_revision,
    _IssueProcessingStageHandler,
    _PrProcessingStageHandler,
    _reconciliation_admission_deferral,
    _reconciliation_request_error,
    _StartupReconciliationHandler,
)
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.github_pending_work import (
    PendingObligation,
    PendingReason,
    PendingWorkOwnershipError,
    PendingWorkPersistenceError,
    PendingWorkScheduler,
    PendingWorkStore,
    StageOutcome,
    WorkIdentity,
)
from auto_coder.github_request_governor import GitHubRequestDeferred, GitHubRequestGovernor
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.logger_config import setup_logger
from auto_coder.parent_issue_reconciliation import ParentOperationalError, ParentSpecificationError
from auto_coder.pr_processor import PR_PROCESSING_STAGE
from auto_coder.util.gh_cache import GitHubClient, OpenGitHubEntities, OpenGitHubIssue, get_ghapi_client
from auto_coder.util.github_request_outcome import (
    DeliveryCertainty,
    DiagnosticTransport,
    GitHubApiOutcome,
    GitHubRequestContext,
    GitHubRequestError,
    GitHubRequestOutcome,
    GitHubRequestRefused,
    GitHubResponseMetadata,
    RequestProvenance,
    configure_github_request_boundary,
)
from tests.pr_automation_fakes import single_commit_history


def _github_error(classification, *, delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED, retry_after=0.0, status=403):
    outcome = GitHubRequestOutcome(
        GitHubRequestContext("op", "attempt", "test", "https://api.github.com", "GET", "read", "/repos/{owner}/{repo}"),
        None if classification is GitHubApiOutcome.REFUSED else status,
        classification,
        RequestProvenance.NETWORK,
        delivery,
        GitHubResponseMetadata(retry_after_seconds=retry_after),
        1,
    )
    if classification is GitHubApiOutcome.REFUSED:
        return GitHubRequestRefused(outcome)
    return GitHubRequestError(outcome)


@pytest.mark.parametrize("marker", ["directive", "branch"])
def test_startup_owner_lookup_transport_failure_is_retained_and_resumed(tmp_path, monkeypatch, marker):
    """An uncertain owner retains capacity and startup work without stopping the daemon."""
    error = _github_error(GitHubApiOutcome.TRANSPORT_FAILURE, delivery=DeliveryCertainty.INDETERMINATE, status=None)
    pr = {"number": 108, "body": "Closes #100" if marker == "directive" else "", "head": {"ref": "issue-100-work" if marker == "branch" else "work"}}

    class StartupGithub:
        failed = True
        enumerations = 0

        def get_open_pull_requests(self, repo):
            return [pr]

        def get_issue_strict(self, repo, number):
            if self.failed:
                raise error
            return {"number": number, "state": "closed"}

        get_issue = get_issue_strict

        def get_issue_details(self, issue):
            return issue

        def get_connected_prs(self, repo, number, strict=False):
            return []

        def get_pull_request(self, repo, number):
            return {"number": number, "state": "open", "merged": False}

        def get_pr_details(self, pull_request):
            return pull_request

        def get_open_entities_strict(self, repo):
            self.enumerations += 1
            return OpenGitHubEntities()

    github = StartupGithub()
    slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json")
    owner = ImplementationOwner("issue", 100)
    assert slots.reserve(owner) is True
    store = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repo: store)
    engine = AutomationEngine(github, AutomationConfig())
    engine.implementation_slots = slots
    identity = WorkIdentity("owner/repo", "startup", STARTUP_RECONCILIATION_STAGE)

    async def scenario():
        engine._loop = asyncio.get_running_loop()
        engine._startup_reconciliation_event = asyncio.Event()
        engine._shutdown_event = asyncio.Event()
        task = asyncio.create_task(engine._perform_startup_reconciliation("owner/repo"))
        try:
            for _ in range(300):
                if store.get(identity) is not None:
                    break
                await asyncio.sleep(0.01)
            obligation = store.get(identity)
            assert obligation is not None
            assert obligation.reason is PendingReason.INDETERMINATE
            assert obligation.unfinished_effects == (STARTUP_RECONCILIATION_EFFECT,)
            assert obligation.last_error == "GitHub request failed: transport_failure"
            assert not task.done()
            assert engine.startup_reconciled is False
            assert github.enumerations == 0
            assert slots.active_owners() == (owner,)
            assert slots.snapshot().owners[0].implementation_prs == ()
            assert slots.reserve(ImplementationOwner("pr", 108)) is False

            github.failed = False
            handler = _StartupReconciliationHandler(engine, "owner/repo")
            outcome = await asyncio.to_thread(handler.dispatch, obligation)
            assert outcome.error is None
            assert outcome.completed_effects == (STARTUP_RECONCILIATION_EFFECT,)
            assert store.complete_effect(identity, STARTUP_RECONCILIATION_EFFECT) is True
            await asyncio.wait_for(task, timeout=2)
            assert engine.startup_reconciled is True
            assert github.enumerations == 1
            assert store.get(identity) is None
            assert slots.active_owners() == (owner,)
            assert slots.snapshot().owners[0].implementation_prs == (108,)
        finally:
            engine._shutdown_event.set()
            await asyncio.wait_for(task, timeout=2)

    asyncio.run(scenario())


class _FakePrGithub:
    """A minimal stand-in for the GitHubClient PR-metadata adapter methods."""

    def __init__(self, responses):
        # responses: pr_number -> list of (dict | Exception), popped in order
        self._responses = {number: list(values) for number, values in responses.items()}
        self._observed_prs = {}
        self.calls: list[tuple] = []

    def get_pr_automation_history_strict(self, _repository, pr_number):
        return single_commit_history(self._observed_prs[pr_number]["head"]["sha"])

    def get_pull_request_metadata_strict(self, repo_name, pr_number):
        self.calls.append(("get_pull_request_metadata_strict", repo_name, pr_number))
        value = self._responses[pr_number].pop(0)
        if isinstance(value, Exception):
            raise value
        self._observed_prs[pr_number] = value
        return value

    def get_pr_details(self, raw):
        head = raw.get("head") or {}
        user = raw.get("user") or {}
        return {
            "number": raw.get("number"),
            "title": raw.get("title", ""),
            "body": raw.get("body", ""),
            "head": {"ref": head.get("ref", "branch"), "sha": head.get("sha")},
            "author_id": user.get("id"),
            "user": user,
        }


class _FakeIssueGithub:
    """A minimal stand-in for the GitHubClient Issue-snapshot adapter methods."""

    def __init__(self, responses):
        self._responses = {number: list(values) for number, values in responses.items()}
        self.calls: list[tuple] = []

    def get_issue_dispatch_snapshot_strict(self, repo_name, issue_number):
        self.calls.append(("get_issue_dispatch_snapshot_strict", repo_name, issue_number))
        value = self._responses[issue_number].pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def get_direct_sub_issues_strict(self, repo_name, issue_number):
        return []


class _BarrierIssueGithub(_FakeIssueGithub):
    """Wire-target recorder that can hold the real production handler entry."""

    def __init__(self, responses):
        super().__init__(responses)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False

    def get_issue_dispatch_snapshot_strict(self, repo_name, issue_number):
        self.calls.append(("get_issue_dispatch_snapshot_strict", repo_name, issue_number))
        if self.block:
            self.entered.set()
            assert self.release.wait(5), "barrier-held production handler was not released"
        value = self._responses[issue_number].pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def _skip_all_prs_config() -> AutomationConfig:
    config = AutomationConfig()
    config.PR_ALLOWLIST = []  # deterministic SKIPPED outcome without further GitHub calls
    return config


def _skip_all_issues_config() -> AutomationConfig:
    config = AutomationConfig()
    config.ISSUE_ALLOWLIST = []  # deterministic SKIPPED outcome without further GitHub calls
    return config


# ---------------------------------------------------------------------------
# REQ-002 / REQ-007: registering the stage handlers actually consumes durable
# obligations instead of leaving them retained forever.
# ---------------------------------------------------------------------------


def test_pr_processing_scheduler_snapshot_no_longer_reports_missing_handler(tmp_path):
    store = PendingWorkStore(tmp_path / "pending.db")
    identity = WorkIdentity("owner/repo", "pr:1", PR_PROCESSING_STAGE, "sha1")
    store.defer(identity, _github_error(GitHubApiOutcome.SECONDARY_THROTTLED), ("authoritative-refresh", "pr-processing"))

    unregistered_scheduler = PendingWorkScheduler(store, repository="owner/repo")
    unregistered_snapshot = next(item for item in unregistered_scheduler.snapshot() if item["stage"] == PR_PROCESSING_STAGE)
    assert unregistered_snapshot["blocked"] == "no registered stage handler"

    github = _FakePrGithub({})
    engine = AutomationEngine(github, AutomationConfig())
    engine.pending_work_scheduler = PendingWorkScheduler(store, repository="owner/repo")
    engine.pending_work_scheduler.register_handler(PR_PROCESSING_STAGE, _PrProcessingStageHandler(engine, "owner/repo"))

    registered_snapshot = next(item for item in engine.pending_work_scheduler.snapshot() if item["stage"] == PR_PROCESSING_STAGE)
    assert registered_snapshot["blocked"] is None


def test_pr_processing_resumes_automatically_without_new_webhook(tmp_path):
    """AS-001-style: a deferred PR evaluation resumes on its own eligible wait,
    through the real _process_single_candidate entrypoint, with no operator
    action or new webhook."""
    store = PendingWorkStore(tmp_path / "pending.db")
    fresh_pr = {"number": 42, "state": "open", "head": {"ref": "work", "sha": "headsha1"}, "body": "<!-- auto-coder:local-llm -->", "title": "t", "user": {"login": "contributor", "id": 999}}
    github = _FakePrGithub({42: [fresh_pr]})
    engine = AutomationEngine(github, _skip_all_prs_config())
    engine.pending_work_scheduler = PendingWorkScheduler(store, repository="owner/repo", poll_interval=0.02)
    engine.pending_work_scheduler.register_handler(PR_PROCESSING_STAGE, _PrProcessingStageHandler(engine, "owner/repo"))

    identity = WorkIdentity("owner/repo", "pr:42", PR_PROCESSING_STAGE, "headsha1")
    store.defer(identity, _github_error(GitHubApiOutcome.REFUSED, delivery=DeliveryCertainty.DEFINITELY_NOT_SENT), ("authoritative-refresh", "pr-processing"), governor_deadline=time.time())

    async def scenario():
        shutdown = asyncio.Event()
        task = asyncio.create_task(engine.pending_work_scheduler.run(shutdown))
        try:
            for _ in range(300):
                if store.get(identity) is None:
                    break
                await asyncio.sleep(0.01)
            # Deleting the final durable effect happens inside the worker
            # thread just before the scheduler task finishes its in-memory
            # claim bookkeeping.  Do not turn that successful completion
            # tail into a shutdown cancellation: wait until the claimed task
            # has actually settled before stopping the scheduler.
            for _ in range(300):
                if not engine.pending_work_scheduler._tasks:
                    break
                await asyncio.sleep(0.01)
        finally:
            shutdown.set()
            await asyncio.wait_for(task, timeout=2)

    asyncio.run(scenario())

    assert store.get(identity) is None, "obligation was never resumed and completed"
    assert ("get_pull_request_metadata_strict", "owner/repo", 42) in github.calls
    # No compensating/duplicate GitHub traffic (REQ-008): exactly one refresh.
    assert github.calls.count(("get_pull_request_metadata_strict", "owner/repo", 42)) == 1


def test_issue_processing_resumes_automatically_without_new_webhook(tmp_path):
    store = PendingWorkStore(tmp_path / "pending.db")
    fresh_issue = {"number": 7, "title": "Title", "body": "Body", "labels": [], "user": {"id": 999}}
    github = _FakeIssueGithub({7: [fresh_issue]})
    engine = AutomationEngine(github, _skip_all_issues_config())
    engine.pending_work_scheduler = PendingWorkScheduler(store, repository="owner/repo", poll_interval=0.02)
    engine.pending_work_scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))

    revision = _issue_content_revision(fresh_issue)
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, revision)
    store.defer(identity, _github_error(GitHubApiOutcome.PRIMARY_THROTTLED), ("authoritative-refresh", ISSUE_PROCESSING_STAGE), governor_deadline=time.time())

    async def scenario():
        shutdown = asyncio.Event()
        task = asyncio.create_task(engine.pending_work_scheduler.run(shutdown))
        try:
            for _ in range(300):
                if store.get(identity) is None:
                    break
                await asyncio.sleep(0.01)
        finally:
            shutdown.set()
            await asyncio.wait_for(task, timeout=2)

    asyncio.run(scenario())

    assert store.get(identity) is None, "obligation was never resumed and completed"
    assert ("get_issue_dispatch_snapshot_strict", "owner/repo", 7) in github.calls


@pytest.mark.parametrize("active_repository", ["acme/alpha", "acme/beta"])
def test_production_binding_isolates_equal_issue_due_and_overlapping_recovery(tmp_path, monkeypatch, active_repository):
    """REQ-009: shared persistence cannot cross production handler ownership."""
    repositories = ("acme/alpha", "acme/beta")
    passive_repository = next(repo for repo in repositories if repo != active_repository)
    issue = {"number": 5411, "title": "Same", "body": "Same", "labels": [], "user": {"id": 999}}
    revision = _issue_content_revision(issue)
    store = PendingWorkStore(tmp_path / "shared-pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: store)

    github_by_repo = {repo: _BarrierIssueGithub({5411: [dict(issue), dict(issue)]}) for repo in repositories}
    engines = {repo: AutomationEngine(github_by_repo[repo], _skip_all_issues_config()) for repo in repositories}
    for repo, engine in engines.items():
        engine._bind_pending_work_scheduler(repo)
        assert set(engine.pending_work_scheduler._handlers) == {
            "startup-reconciliation",
            "pr-processing",
            ISSUE_PROCESSING_STAGE,
            "codex-retry-handoff",
            "managed-readiness-projection",
        }

        readiness = engine.pending_work_scheduler._handlers["managed-readiness-projection"]
        assert readiness.repository == repo and readiness.github is github_by_repo[repo]

    def retain_through_production(repo):
        result = CandidateProcessingResult(type="issue", number=5411, title="Same")
        engines[repo]._defer_issue_evaluation(
            repo,
            5411,
            issue,
            _github_error(GitHubApiOutcome.PRIMARY_THROTTLED),
            result,
        )
        return WorkIdentity(repo, "issue:5411", ISSUE_PROCESSING_STAGE, revision)

    identities = {repo: retain_through_production(repo) for repo in repositories}
    foreign_before = store.get(identities[active_repository])

    async def dispatch_one_repository():
        scheduler = engines[passive_repository].pending_work_scheduler
        await scheduler._dispatch_due()
        await asyncio.gather(*tuple(scheduler._tasks))

    asyncio.run(dispatch_one_repository())

    assert github_by_repo[passive_repository].calls == [("get_issue_dispatch_snapshot_strict", passive_repository, 5411)]
    assert github_by_repo[active_repository].calls == []
    assert store.get(identities[passive_repository]) is None
    assert store.get(identities[active_repository]) == foreign_before

    # Clear the retained foreign due row through its owner, then recreate both
    # identities as interrupted work to exercise restart recovery overlap.
    async def dispatch_owner():
        scheduler = engines[active_repository].pending_work_scheduler
        await scheduler._dispatch_due()
        await asyncio.gather(*tuple(scheduler._tasks))

    asyncio.run(dispatch_owner())
    identities = {repo: retain_through_production(repo) for repo in repositories}
    for identity in identities.values():
        store.mark_running(identity)

    active_github = github_by_repo[active_repository]
    active_github.block = True

    async def overlap_recovery():
        active_scheduler = engines[active_repository].pending_work_scheduler
        passive_scheduler = engines[passive_repository].pending_work_scheduler
        active_task = asyncio.create_task(active_scheduler._recover_interrupted())
        assert await asyncio.to_thread(active_github.entered.wait, 2)
        assert store.get(identities[active_repository]).status == "running"

        await passive_scheduler._recover_interrupted()
        await asyncio.gather(*tuple(passive_scheduler._tasks))
        assert store.get(identities[passive_repository]) is None
        assert store.get(identities[active_repository]) is not None
        active_github.release.set()
        await asyncio.wait_for(active_task, 2)
        await asyncio.gather(*tuple(active_scheduler._tasks))

    asyncio.run(overlap_recovery())

    assert store.get(identities[active_repository]) is None
    for repo in repositories:
        wire_targets = [call[1:] for call in github_by_repo[repo].calls]
        assert wire_targets == [(repo, 5411), (repo, 5411)]


@pytest.mark.parametrize("recover_on_startup", [True, False])
def test_interrupted_issue_recovery_does_not_block_other_work_or_shutdown(tmp_path, recover_on_startup):
    store = PendingWorkStore(tmp_path / "pending.db")
    issue = {"number": 7, "title": "Title", "body": "Body", "labels": [], "user": {"id": 999}}
    github = _BarrierIssueGithub({7: [issue], 8: [{**issue, "number": 8}]})
    github.block = True
    engine = AutomationEngine(github, _skip_all_issues_config())
    scheduler = PendingWorkScheduler(store, repository="owner/repo", poll_interval=0.02)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    interrupted = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    error = _github_error(GitHubApiOutcome.REFUSED, delivery=DeliveryCertainty.DEFINITELY_NOT_SENT)
    effects = ("authoritative-refresh", ISSUE_PROCESSING_STAGE)

    async def scenario():
        shutdown = asyncio.Event()
        if recover_on_startup:
            store.defer(interrupted, error, effects, governor_deadline=time.time())
            store.mark_running(interrupted)
        task = asyncio.create_task(scheduler.run(shutdown))
        try:
            if not recover_on_startup:
                await asyncio.sleep(0.05)
                store.defer(interrupted, error, effects, governor_deadline=time.time())
                store.mark_running(interrupted)
                scheduler.wake()
            assert await asyncio.to_thread(github.entered.wait, 2)

            # The unrelated row uses a separate handler so only the recovered
            # production Issue strict read is held at the barrier.
            class OtherHandler:
                def dispatch(self, obligation):
                    return StageOutcome(completed_effects=obligation.unfinished_effects)

                recover = dispatch

            scheduler.register_handler("other", OtherHandler())
            other_identity = WorkIdentity("owner/repo", "other:8", "other")
            store.defer(other_identity, error, ("other-effect",), governor_deadline=time.time())
            scheduler.wake()
            for _ in range(200):
                if store.get(other_identity) is None:
                    break
                await asyncio.sleep(0.01)
            assert store.get(other_identity) is None
            assert store.get(interrupted).status == "running"
            shutdown.set()
            await asyncio.wait_for(task, 2)
            retained = store.get(interrupted)
            assert retained is not None
            assert retained.status == "running"
            assert retained.unfinished_effects == effects
        finally:
            github.release.set()
            shutdown.set()
            await asyncio.wait_for(task, 2)

    asyncio.run(scenario())


def test_production_binding_rejects_scp_style_git_remote(tmp_path, monkeypatch):
    store = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: store)
    engine = AutomationEngine(_FakeIssueGithub({}), AutomationConfig())
    original_scheduler = engine.pending_work_scheduler

    with pytest.raises(PendingWorkOwnershipError):
        engine._bind_pending_work_scheduler("git@github.com:acme/repo")

    assert engine.pending_work_scheduler is original_scheduler
    assert engine._pending_work_repository_key is None


# ---------------------------------------------------------------------------
# REQ-003 / REQ-006: stale observations must not authorize a newer generation,
# and a stale handler must not fabricate a re-evaluation of the new state.
# ---------------------------------------------------------------------------


def _fail_if_called(*_args, **_kwargs):
    raise AssertionError("a stale-revision obligation must not authorize a new evaluation")


@pytest.mark.parametrize("case", ["current", "missing-author", "changed-history", "unverified-bot"])
def test_pr_resumption_uses_one_strict_observation_before_adjudication(case, monkeypatch, tmp_path):
    raw = {"number": 42, "state": "open", "user": {"login": "contributor", "id": 999}, "head": {"ref": "topic", "sha": "headsha1"}, "body": "<!-- auto-coder:local-llm -->"}
    if case == "missing-author":
        del raw["user"]
    if case == "unverified-bot":
        raw["user"]["login"] = "unrelated[bot]"
    github = _FakePrGithub({42: [raw]})
    if case == "changed-history":
        monkeypatch.setattr(github, "get_pr_automation_history_strict", lambda *_: single_commit_history("headsha2"))
    engine = AutomationEngine(github, _skip_all_prs_config())
    checks = []
    monkeypatch.setattr(engine, "refresh_review_adjudications", lambda repo, pr: checks.append((repo, pr["number"], pr["head"]["sha"])))
    monkeypatch.setattr(engine, "_get_implementation_slots", _fail_if_called)
    effects = ("authoritative-refresh", "pr-processing")
    identity = WorkIdentity("owner/repo", "pr:42", PR_PROCESSING_STAGE, "headsha1")
    store = PendingWorkStore(tmp_path / "pending.db")
    store.defer(identity, _github_error(GitHubApiOutcome.REFUSED, delivery=DeliveryCertainty.DEFINITELY_NOT_SENT), effects, governor_deadline=time.time())
    store.mark_running(identity)
    outcome = _PrProcessingStageHandler(engine, "owner/repo").dispatch(store.get(identity))
    PendingWorkScheduler(store, repository="owner/repo")._apply_outcome(identity, outcome)
    remaining = store.get(identity)
    if case == "current":
        assert remaining is None
    else:
        assert remaining and remaining.status == "waiting" and remaining.unfinished_effects == effects
    assert github.calls == [("get_pull_request_metadata_strict", "owner/repo", 42)]
    assert checks == ([("owner/repo", 42, "headsha1")] if case == "current" else [])
    assert outcome == (StageOutcome(completed_effects=effects) if case == "current" else StageOutcome())


def test_pr_stage_handler_supersedes_when_head_changed_while_waiting():
    github = _FakePrGithub({42: [{"number": 42, "head": {"ref": "work", "sha": "headsha2"}, "body": "", "title": "t", "user": {"id": 1}}]})
    engine = AutomationEngine(github, AutomationConfig())
    engine._process_single_candidate = _fail_if_called
    handler = _PrProcessingStageHandler(engine, "owner/repo")
    obligation = PendingObligation(WorkIdentity("owner/repo", "pr:42", PR_PROCESSING_STAGE, "headsha1"), PendingReason.THROTTLED, 0.0, ("authoritative-refresh", "pr-processing"))

    outcome = handler.dispatch(obligation)

    assert outcome == StageOutcome(superseded=True)


def test_issue_stage_handler_supersedes_when_body_changed_while_waiting():
    github = _FakeIssueGithub({7: [{"number": 7, "title": "Title", "body": "A materially different body", "labels": []}]})
    engine = AutomationEngine(github, AutomationConfig())
    engine._process_single_candidate = _fail_if_called
    handler = _IssueProcessingStageHandler(engine, "owner/repo")
    stale_revision = _issue_content_revision({"title": "Title", "body": "Original body"})
    obligation = PendingObligation(WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, stale_revision), PendingReason.ADMISSION_DEFERRED, 0.0, ("authoritative-refresh", ISSUE_PROCESSING_STAGE))

    outcome = handler.dispatch(obligation)

    assert outcome == StageOutcome(superseded=True)


# ---------------------------------------------------------------------------
# REQ-005 / REQ-006: a second operational failure during resumption re-defers
# rather than silently dropping or completing the obligation.
# ---------------------------------------------------------------------------


def test_pr_stage_handler_redefers_on_second_operational_failure():
    second_failure = _github_error(GitHubApiOutcome.SECONDARY_THROTTLED)
    github = _FakePrGithub({42: [second_failure]})
    engine = AutomationEngine(github, AutomationConfig())
    handler = _PrProcessingStageHandler(engine, "owner/repo")
    obligation = PendingObligation(WorkIdentity("owner/repo", "pr:42", PR_PROCESSING_STAGE, "headsha1"), PendingReason.THROTTLED, 0.0, ("authoritative-refresh", "pr-processing"), throttle_attempts=1)

    outcome = handler.dispatch(obligation)

    assert outcome.error is second_failure
    assert outcome.superseded is False
    assert outcome.completed_effects == ()


def test_issue_stage_handler_redefers_on_second_operational_failure():
    second_failure = _github_error(GitHubApiOutcome.AUTHENTICATION_FAILURE)
    github = _FakeIssueGithub({7: [second_failure]})
    engine = AutomationEngine(github, AutomationConfig())
    handler = _IssueProcessingStageHandler(engine, "owner/repo")
    obligation = PendingObligation(WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, "rev"), PendingReason.ADMISSION_DEFERRED, 0.0, ("authoritative-refresh", ISSUE_PROCESSING_STAGE))

    outcome = handler.dispatch(obligation)

    assert outcome.error is second_failure


# ---------------------------------------------------------------------------
# REQ-001 / REQ-002: production evaluation preserves a typed GitHub failure as
# a durable obligation rather than a plain error, at the Issue hierarchy
# observation boundary (mirrors pr_processor.process_pull_request's own
# GitHubRequestError handling for PRs).
# ---------------------------------------------------------------------------


def test_reconciliation_deferral_classification_never_parses_messages():
    misleading = ParentOperationalError("request_in_flight; definitely_not_sent")

    assert _reconciliation_admission_deferral(misleading) is None


@pytest.mark.parametrize("declared_parent", [True, False])
def test_native_target_transport_failure_defers_candidate_without_dispatch(tmp_path, monkeypatch, declared_parent):
    engine, store, issue = _native_pending_engine(tmp_path, monkeypatch)
    if declared_parent:
        issue["body"] += "\nParent-Issue: #6"
    error = _github_error(GitHubApiOutcome.TRANSPORT_FAILURE, delivery=DeliveryCertainty.INDETERMINATE, status=None)
    engine.github.get_issue_dispatch_snapshot_strict = MagicMock(side_effect=error)

    with patch.object(engine, "_process_single_candidate_reserved") as implementation:
        result = engine._process_single_candidate_unified("owner/repo", Candidate(type="issue", data=dict(issue), priority=0), engine.config)

    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert result.success is False
    assert result.refill_retry_required is True
    assert result.error == "GitHub request failed: transport_failure"
    assert "delivery=indeterminate_after_possible_send" in result.target_reason
    obligation = store.get(WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue)))
    assert obligation is not None
    assert obligation.reason is PendingReason.INDETERMINATE
    assert obligation.throttle_attempts == 0
    engine.pending_work_scheduler.wake.assert_called_once_with()
    engine.github.get_issue_dispatch_snapshot_strict.assert_called_once_with("owner/repo", 7)
    implementation.assert_not_called()


def test_reconciliation_transport_classification_requires_explicit_typed_cause():
    misleading = ParentOperationalError("GitHub request failed: transport_failure")
    assert _reconciliation_request_error(misleading) is None
    transport = _github_error(GitHubApiOutcome.TRANSPORT_FAILURE, delivery=DeliveryCertainty.INDETERMINATE, status=None)
    misleading.__context__ = transport
    assert _reconciliation_request_error(misleading) is None
    misleading.__cause__ = transport
    assert _reconciliation_request_error(misleading) is transport


def test_reconciliation_deferral_classification_ignores_unrelated_suppressed_context():
    deferred = _admission_deferral()
    independent = None
    try:
        raise deferred
    except GitHubRequestDeferred:
        try:
            raise RuntimeError("independent programming failure") from None
        except RuntimeError as programming_error:
            independent = programming_error
            wrapped = ParentOperationalError("relationship adapter failed")
            wrapped.__cause__ = programming_error

    assert independent is not None
    assert independent.__context__ is deferred
    assert independent.__suppress_context__ is True
    assert _reconciliation_admission_deferral(wrapped) is None


def _admission_deferral() -> GitHubRequestDeferred:
    context = GitHubRequestContext(
        "op",
        "attempt",
        "relationship-reconciliation",
        "https://api.github.com",
        "GET",
        "read",
        "/repos/{repo}/issues/{number}/dependencies",
        "owner/repo",
        "issue:7",
        strict_read=True,
    )
    return GitHubRequestDeferred(context, "request_in_flight", retry_at=time.time() + 20)


def _admitted_issue_engine(monkeypatch, tmp_path, issue):
    store = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: store)
    GitHubClient.reset_singleton()
    github = GitHubClient.get_instance("token")
    github.get_issue_dispatch_snapshot_strict = MagicMock(return_value=dict(issue))
    github.get_direct_sub_issues_strict = MagicMock(return_value=[])
    engine = AutomationEngine(github, AutomationConfig())
    engine._is_issue_author_allowed = MagicMock(return_value=True)
    engine._reconcile_parent_issue = MagicMock(return_value=dict(issue))
    engine._reconcile_validation_snapshot = MagicMock(return_value=dict(issue))
    engine._is_issue_specification_validation_enabled = MagicMock(return_value=False)
    engine._is_issue_decomposition_validation_enabled = MagicMock(return_value=False)
    validator = MagicMock()
    validator.is_reissue_required.return_value = False
    validator.identity.return_value = "current-identity"
    engine._get_specification_validator = MagicMock(return_value=validator)
    decomposition_validator = MagicMock()
    decomposition_validator.is_reissue_required.return_value = False
    engine._get_decomposition_validator = MagicMock(return_value=decomposition_validator)
    engine.pending_work_scheduler = MagicMock()
    return engine, store


def test_refill_deferral_persistence_failure_pauses_repository(tmp_path, monkeypatch):
    """#2446 REQ-002/007: failed timed handoff is a repository fault."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "Faulted",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    sibling = {**issue, "id": 80, "number": 8, "title": "Sibling"}
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    retained_identity = WorkIdentity("owner/repo", "issue:99", ISSUE_PROCESSING_STAGE, "retained")
    store.defer(
        retained_identity,
        _admission_deferral(),
        (ISSUE_PROCESSING_REFRESH_EFFECT,),
    )
    deferred = _admission_deferral()
    engine.github.get_open_entities_strict = MagicMock(return_value=OpenGitHubEntities(issues=[OpenGitHubIssue(7), OpenGitHubIssue(8)]))
    engine.github.get_issue_details = MagicMock(side_effect=lambda value: value)
    engine.github.get_parent_issue_number_strict = MagicMock(return_value=None)
    engine.github.get_issue_dispatch_snapshot_strict.side_effect = [
        dict(issue),
        dict(sibling),
        deferred,
    ]
    monkeypatch.setattr(
        store,
        "defer",
        MagicMock(side_effect=PendingWorkPersistenceError("pending store is unwritable")),
    )

    with patch.object(engine, "_process_single_candidate_reserved") as implementation:
        assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is True

    assert implementation.call_count == 0
    assert store.get(retained_identity) is not None
    assert engine._refill_admission_paused("owner/repo", 8)
    assert engine.get_status()["refill_faults"] == [
        {
            "repository": "owner/repo",
            "target": None,
            "phase": "pending_work_persistence",
            "exception_class": "PendingWorkPersistenceError",
            "disposition": "intervention_required",
            "retry_not_before": None,
        }
    ]


def test_refill_enumeration_persistence_read_failure_is_visible(tmp_path, monkeypatch):
    """#2446 REQ-008: an unreadable admission store is an operational fault."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "Faulted",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json")
    engine.github.get_open_entities_strict = MagicMock(return_value=OpenGitHubEntities(issues=[OpenGitHubIssue(7)]))
    monkeypatch.setattr(
        store,
        "all_pending",
        MagicMock(side_effect=PendingWorkPersistenceError("pending store unreadable")),
    )

    console = io.StringIO()
    log_file = tmp_path / "refill-fault.log"
    setup_logger(log_level="INFO", log_file=str(log_file), stream=console)
    try:
        assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is True
    finally:
        setup_logger(log_level="INFO")
    assert engine.get_status()["refill_faults"] == [
        {
            "repository": "owner/repo",
            "target": None,
            "phase": "refill_enumeration_persistence",
            "exception_class": "PendingWorkPersistenceError",
            "disposition": "intervention_required",
            "retry_not_before": None,
        }
    ]
    for diagnostics in (console.getvalue(), log_file.read_text()):
        assert "ERROR" in diagnostics
        assert "PendingWorkPersistenceError" in diagnostics
        assert "Traceback" in diagnostics


def test_intervention_pause_keeps_changed_pending_issue_unfinished(tmp_path, monkeypatch):
    """#2446 REQ-004: pending entry checks the pause before strict refresh."""
    issue = {
        "number": 7,
        "title": "Original",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "state": "open",
        "labels": [{"name": "implementation-ready"}],
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    identity = WorkIdentity(
        "owner/repo",
        "issue:7",
        ISSUE_PROCESSING_STAGE,
        _issue_content_revision(issue),
    )
    obligation = store.defer(
        identity,
        _admission_deferral(),
        (ISSUE_PROCESSING_REFRESH_EFFECT,),
        governor_deadline=0,
    )
    engine._record_refill_fault(
        "owner/repo",
        7,
        "candidate_dispatch",
        RuntimeError("unknown effect"),
        "intervention_required",
    )
    scheduler = PendingWorkScheduler(store, repository="owner/repo")
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    engine.github.get_issue_dispatch_snapshot_strict.reset_mock()

    asyncio.run(scheduler._claim_and_run(obligation, scheduler._handlers[ISSUE_PROCESSING_STAGE].dispatch))

    engine.github.get_issue_dispatch_snapshot_strict.assert_not_called()
    retained = store.get(identity)
    assert retained is not None
    assert retained.unfinished_effects == (ISSUE_PROCESSING_REFRESH_EFFECT,)
    assert engine._refill_admission_paused("owner/repo", 7)


def test_refill_enumeration_deferral_resumes_only_at_durable_deadline(tmp_path, monkeypatch):
    """#2446 REQ-007: initial refill refusal enters timed pending work."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "Deferred",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json")
    engine.github.get_open_entities_strict = MagicMock(return_value=OpenGitHubEntities(issues=[OpenGitHubIssue(7)]))
    engine.github.get_parent_issue_number_strict = MagicMock(return_value=None)
    deadline = time.time() + 600
    context = GitHubRequestContext(
        "op",
        "attempt",
        "issue-dispatch-snapshot",
        "https://api.github.com",
        "GET",
        "read",
        "/repos/{repo}/issues/{number}",
        "owner/repo",
        "issue:7",
        strict_read=True,
    )
    deferred = GitHubRequestDeferred(context, "request_in_flight", retry_at=deadline)
    engine.github.get_issue_dispatch_snapshot_strict.side_effect = [
        deferred,
        dict(issue),
    ]

    assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is True
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, "")
    obligation = store.get(identity)
    assert obligation is not None
    assert obligation.not_before >= deadline
    assert engine.github.get_issue_dispatch_snapshot_strict.call_count == 1

    # A duplicate refill opportunity consults the retained deadline before
    # another strict target read.
    assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is True
    assert engine.github.get_issue_dispatch_snapshot_strict.call_count == 1

    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: deadline + 1)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))
    engine.pending_work_scheduler = scheduler
    completed = CandidateProcessingResult(type="issue", number=7, success=True, target_outcome=ExplicitTargetOutcome.SUCCESS)
    engine._process_single_candidate = MagicMock(return_value=completed)

    async def resume():
        await scheduler._dispatch_due()
        if scheduler._tasks:
            await asyncio.gather(*tuple(scheduler._tasks))

    asyncio.run(resume())

    assert engine.github.get_issue_dispatch_snapshot_strict.call_count == 2
    engine._process_single_candidate.assert_called_once()
    assert store.get(identity) is None


@pytest.mark.parametrize(
    "reason",
    [
        "request_in_flight",
        "admission_queue",
        "mutation_spacing",
        "request_rolling_window",
        "mutation_minute_window",
        "mutation_hour_window",
        "governor_initialization_contention",
        "governor_transaction_contention",
        "rate_limit_cooldown",
    ],
)
def test_initial_dispatch_snapshot_retains_supported_admission_deferral(tmp_path, monkeypatch, reason):
    """The first production strict read returns Deferred instead of escaping."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "Carried title",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    context = GitHubRequestContext(
        "op",
        "attempt",
        "issue-dispatch-snapshot",
        "https://api.github.com",
        "GET",
        "read",
        "/repos/{repo}/issues/{number}",
        "owner/repo",
        "issue:7",
        strict_read=True,
    )
    deferred = GitHubRequestDeferred(context, reason, retry_at=time.time() + 20)
    engine.github.get_issue_dispatch_snapshot_strict.side_effect = deferred

    with patch.object(engine, "_process_single_candidate_reserved") as implementation:
        result = engine._process_single_candidate_unified(
            "owner/repo",
            Candidate(type="issue", data=dict(issue), priority=0, issue_number=7),
            engine.config,
            origin="capacity-refill-intake",
        )

    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    obligation = store.get(identity)
    assert result.success is False
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert result.refill_retry_required is True
    assert obligation is not None
    assert obligation.reason is PendingReason.ADMISSION_DEFERRED
    assert obligation.not_before >= deferred.retry_at
    assert obligation.unfinished_effects == (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE)
    assert f"reason={reason}" in (result.target_reason or "")
    assert "api_origin=https://api.github.com" in (result.target_reason or "")
    engine.pending_work_scheduler.wake.assert_called_once_with()
    implementation.assert_not_called()


def test_initial_dispatch_snapshot_retains_real_governor_cooldown(tmp_path, monkeypatch):
    """A wire-observed cooldown is retained at the real strict-reader boundary."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "Carried title",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    store = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda _repository: store)
    governor = GitHubRequestGovernor(store_path=tmp_path / "governor.sqlite3", wait_budget=0)
    sends: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sends.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "20"}, json={"message": "slow down"}, request=request)

    def client(*_args, **_kwargs):
        return httpx.Client(
            transport=DiagnosticTransport(
                httpx.MockTransport(handler),
                admission_hook=governor.admit_blocking,
                observation_hook=governor.observe,
            )
        )

    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", client)
    configure_github_request_boundary(governor.admit_blocking, governor.observe)
    try:
        cooldown_started_after = time.time()
        with pytest.raises(GitHubRequestError) as throttled:
            get_ghapi_client("token")("/seed")
        assert throttled.value.outcome.classification is GitHubApiOutcome.SECONDARY_THROTTLED

        GitHubClient.reset_singleton()
        github = GitHubClient.get_instance("token")
        engine = AutomationEngine(github, AutomationConfig())
        # Engine construction installs its default hooks; restore the controlled
        # production boundary whose prior response established the cooldown.
        configure_github_request_boundary(governor.admit_blocking, governor.observe)
        engine._is_issue_author_allowed = MagicMock(return_value=True)
        engine.pending_work_scheduler = MagicMock()

        with patch.object(engine, "_process_single_candidate_reserved") as implementation:
            result = engine._process_single_candidate_unified(
                "owner/repo",
                Candidate(type="issue", data=dict(issue), priority=0, issue_number=7),
                engine.config,
                origin="capacity-refill-intake",
            )

        identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
        obligation = store.get(identity)
        assert sends == ["/seed"]
        assert result.success is False
        assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
        assert result.refill_retry_required is True
        assert obligation is not None
        assert obligation.reason is PendingReason.ADMISSION_DEFERRED
        assert obligation.not_before >= cooldown_started_after + 20
        assert "reason=rate_limit_cooldown" in (result.target_reason or "")
        engine.pending_work_scheduler.wake.assert_called_once_with()
        implementation.assert_not_called()
    finally:
        configure_github_request_boundary()
        governor.close()


def test_initial_dispatch_snapshot_does_not_reclassify_unsupported_refusal(tmp_path, monkeypatch):
    """An unusable Governor state remains a failure, not timed pending work."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "T",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    context = GitHubRequestContext(
        "op",
        "attempt",
        "issue-dispatch-snapshot",
        "https://api.github.com",
        "GET",
        "read",
        "/repos/{repo}/issues/{number}",
        "owner/repo",
        "issue:7",
        strict_read=True,
    )
    deferred = GitHubRequestDeferred(context, "governor_state_unavailable", retry_at=time.time() + 20)
    engine.github.get_issue_dispatch_snapshot_strict.side_effect = deferred

    with (
        patch.object(engine, "_process_single_candidate_reserved") as implementation,
        pytest.raises(GitHubRequestDeferred) as raised,
    ):
        engine._process_single_candidate_unified(
            "owner/repo",
            Candidate(type="issue", data=dict(issue), priority=0, issue_number=7),
            engine.config,
            origin="capacity-refill-intake",
        )

    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    assert raised.value is deferred
    assert store.get(identity) is None
    engine.pending_work_scheduler.wake.assert_not_called()
    implementation.assert_not_called()


def test_future_retained_deadline_blocks_duplicate_common_dispatch(tmp_path, monkeypatch):
    """An automatic duplicate cannot refresh a retained target before its deadline."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "Carried title",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    retained = store.defer(identity, _admission_deferral(), (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE))

    result = engine._process_single_candidate_unified(
        "owner/repo",
        Candidate(type="issue", data=dict(issue), priority=0, issue_number=7),
        engine.config,
        origin="worker",
    )

    unchanged = store.get(identity)
    assert unchanged is not None
    assert unchanged.not_before == retained.not_before
    assert unchanged.unfinished_effects == retained.unfinished_effects
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert result.refill_retry_required is True
    assert f"retry_at={retained.not_before}" in (result.target_reason or "")
    engine.github.get_issue_dispatch_snapshot_strict.assert_not_called()

    assert store.manual_retry(identity, now=time.time() - 1) is not None
    engine.github.get_issue_dispatch_snapshot_strict.side_effect = _admission_deferral()
    resumed = engine._process_single_candidate_unified(
        "owner/repo",
        Candidate(type="issue", data=dict(issue), priority=0, issue_number=7),
        engine.config,
        origin="worker",
    )
    assert resumed.target_outcome is ExplicitTargetOutcome.DEFERRED
    engine.github.get_issue_dispatch_snapshot_strict.assert_called_once_with("owner/repo", 7)


def test_future_retained_deadline_blocks_capacity_refill_before_strict_read(tmp_path, monkeypatch):
    """An unrelated capacity wake cannot bypass the retained target deadline."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "Carried title",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    engine.github.get_open_entities_strict = MagicMock(return_value=OpenGitHubEntities(issues=[OpenGitHubIssue(7)]))
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json")
    engine._process_single_candidate = MagicMock()
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    retained = store.defer(identity, _admission_deferral(), (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE))

    completed = asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))

    unchanged = store.get(identity)
    assert completed is True
    assert unchanged is not None
    assert unchanged.not_before == retained.not_before
    assert unchanged.unfinished_effects == retained.unfinished_effects
    engine.github.get_issue_dispatch_snapshot_strict.assert_not_called()
    engine._process_single_candidate.assert_not_called()


def test_future_retained_deadline_blocks_invalidation_worker_before_strict_read(tmp_path, monkeypatch):
    """A duplicate durable notification cannot bypass pending-work timing."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    issue = {
        "id": 70,
        "number": 7,
        "title": "Carried title",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    engine._defer_observed_dependency_wait = MagicMock(return_value=False)
    engine._process_single_candidate = MagicMock()
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    retained = store.defer(identity, _admission_deferral(), (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE))

    async def scenario():
        await engine.invalidate_entity("owner/repo", "issue", 7)
        worker = asyncio.create_task(engine._worker_loop("owner/repo", 0, "issue"))
        try:
            for _ in range(200):
                deferred = engine.invalidations.get_deferred(EntityIdentity("owner/repo", "issue", 7))
                if deferred is not None and engine.active_workers.get(0) is None:
                    return deferred
                await asyncio.sleep(0.01)
            raise AssertionError("invalidation was not retained at the pending-work deadline")
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    invalidation = asyncio.run(scenario())
    unchanged = store.get(identity)
    assert unchanged is not None
    assert unchanged.not_before == retained.not_before
    assert unchanged.unfinished_effects == retained.unfinished_effects
    assert invalidation.retry_not_before == retained.not_before
    engine.github.get_issue_dispatch_snapshot_strict.assert_not_called()
    engine._defer_observed_dependency_wait.assert_not_called()
    engine._process_single_candidate.assert_not_called()


@pytest.mark.parametrize(
    ("later_failure", "expected_reason"),
    [
        pytest.param(
            _github_error(GitHubApiOutcome.AUTHENTICATION_FAILURE, status=401),
            PendingReason.AUTHENTICATION,
            id="authentication",
        ),
        pytest.param(ValueError("malformed Issue snapshot"), PendingReason.EVALUATION_FAILED, id="malformed-response"),
    ],
)
def test_due_resumption_preserves_effects_after_later_snapshot_failure(tmp_path, monkeypatch, later_failure, expected_reason):
    """A failed common evaluation is not an acknowledgement of retained effects."""
    engine, store, issue = _native_pending_engine(tmp_path, monkeypatch)
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    retained = store.defer(identity, _admission_deferral(), (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE))
    assert store.manual_retry(identity, now=time.time() - 1) is not None
    calls = 0

    def strict_snapshot(_repo_name, _item_number, *, fresh=False):
        nonlocal calls
        calls += 1
        if calls == 4:
            raise later_failure
        return dict(issue)

    monkeypatch.setattr(engine.github, "get_issue_dispatch_snapshot_strict", strict_snapshot)
    handler = _IssueProcessingStageHandler(engine, "owner/repo")
    scheduler = PendingWorkScheduler(store, repository="owner/repo")

    with patch.object(engine, "_process_single_candidate_reserved") as implementation:
        asyncio.run(scheduler._run_claimed(retained, handler.dispatch))

    unfinished = store.get(identity)
    assert calls == 4
    assert unfinished is not None
    assert unfinished.reason is expected_reason
    assert unfinished.not_before == 0
    assert unfinished.unfinished_effects == retained.unfinished_effects
    assert unfinished.status == "waiting"
    assert store.due(time.time() + 3600) == []
    implementation.assert_not_called()


@pytest.mark.parametrize("failure_boundary", ["initial_snapshot", "local_job_store", "candidate_processing"])
def test_initial_snapshot_failure_blocks_until_selected_retry(tmp_path, monkeypatch, failure_boundary):
    issue = {"number": 7, "title": "Carried title", "body": "Requirements"}
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    store.defer(identity, _admission_deferral(), (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE, "confirmed"))
    assert store.complete_effect(identity, "confirmed")
    retained = store.manual_retry(identity, now=time.time() - 1)
    assert retained is not None
    failure = ValueError("non-typed Issue evaluation failure")
    if failure_boundary == "initial_snapshot":
        engine.github.get_issue_dispatch_snapshot_strict.side_effect = failure
    elif failure_boundary == "local_job_store":
        monkeypatch.setattr(engine, "_get_local_job_store", MagicMock(side_effect=failure))
    else:
        monkeypatch.setattr(engine, "_get_local_job_store", MagicMock())
        monkeypatch.setattr(engine, "_process_single_candidate_unified", MagicMock(side_effect=failure))
    failed_call = engine.github.get_issue_dispatch_snapshot_strict if failure_boundary == "initial_snapshot" else engine._get_local_job_store if failure_boundary == "local_job_store" else engine._process_single_candidate_unified
    scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: time.time() + 3600)
    scheduler.register_handler(ISSUE_PROCESSING_STAGE, _IssueProcessingStageHandler(engine, "owner/repo"))

    async def scan():
        await scheduler._dispatch_due()
        if scheduler._tasks:
            await asyncio.gather(*tuple(scheduler._tasks))

    async def scenario():
        await scan()
        blocked = store.get(identity)
        assert blocked is not None
        assert blocked.identity == identity
        assert blocked.reason is PendingReason.EVALUATION_FAILED
        assert blocked.last_error == str(failure)
        assert blocked.not_before == 0
        assert blocked.unfinished_effects == retained.unfinished_effects
        assert blocked.throttle_attempts == retained.throttle_attempts
        assert store.due(time.time() + 7200) == []
        await scan()
        scheduler.wake()
        await scan()
        assert engine.github.get_issue_dispatch_snapshot_strict.call_count == 1
        assert failed_call.call_count == 1
        assert store.get(identity) == blocked
        assert scheduler.manual_retry(identity) is not None
        await scan()
        assert engine.github.get_issue_dispatch_snapshot_strict.call_count == 2
        assert failed_call.call_count == 2
        assert store.get(identity).reason is PendingReason.EVALUATION_FAILED

    asyncio.run(scenario())


def test_ordinary_worker_reports_retained_issue_as_deferred(tmp_path, monkeypatch):
    """A successfully retained refusal is pending work, not a worker failure."""
    issue = {
        "id": 70,
        "number": 7,
        "title": "Carried title",
        "body": "## Requirements\nREQ-001: Preserve behavior.",
        "labels": [{"name": "implementation-ready"}],
        "state": "open",
        "user": {"id": 1},
    }
    engine, store = _admitted_issue_engine(monkeypatch, tmp_path, issue)
    engine.config.cloud_mode = False
    deferred = _admission_deferral()
    engine.github.get_issue_dispatch_snapshot_strict.side_effect = deferred
    monkeypatch.setattr("auto_coder.automation_engine.is_item_closed_on_github", lambda *_args: False)
    console = io.StringIO()
    log_file = tmp_path / "worker.log"
    setup_logger(log_level="INFO", log_file=str(log_file), stream=console)

    async def scenario():
        await engine.queue.put(Candidate(type="issue", data=dict(issue), priority=0, issue_number=7))
        worker = asyncio.create_task(engine._worker_loop("owner/repo", 0, "issue"))
        try:
            await asyncio.wait_for(engine.queue.join(), 5)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    try:
        with patch("auto_coder.automation_engine.get_trace_logger") as trace_logger:
            asyncio.run(scenario())
    finally:
        setup_logger(log_level="INFO")

    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    obligation = store.get(identity)
    assert obligation is not None
    for output in (console.getvalue(), log_file.read_text()):
        assert "Worker 0 deferred issue #7" in output
        assert "repository=owner/repo" in output
        assert f"stage={ISSUE_PROCESSING_STAGE}" in output
        assert "reason=request_in_flight" in output
        assert "api_origin=https://api.github.com" in output
        assert f"retry_at={obligation.not_before}" in output
        assert "failed to process issue #7" not in output
        assert "successfully processed issue #7" not in output
    worker_events = [call for call in trace_logger.return_value.log.call_args_list if len(call.args) > 1 and call.args[1] == "Worker 0 deferred issue #7"]
    assert len(worker_events) == 1
    assert worker_events[0].kwargs["details"]["outcome"] == "deferred"


def _native_pending_engine(tmp_path, monkeypatch):
    """A real, already-adopted Issue at the durable reauthorization boundary."""
    from tests.issue_execution_support import adopt_issue

    github = adopt_issue("owner/repo", 7, delegate=MagicMock()).github
    engine = AutomationEngine(github, AutomationConfig(repo_name="owner/repo"))
    engine._is_issue_author_allowed = MagicMock(return_value=True)
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json")
    store = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: store)
    engine.pending_work_scheduler = MagicMock()
    return engine, store, github.issues[7]


@pytest.mark.parametrize("refused_read", [1, 2, 3])
@pytest.mark.parametrize("wrapped", [True, False])
def test_native_target_recheck_retains_admission_deferral(tmp_path, monkeypatch, refused_read, wrapped):
    engine, store, issue = _native_pending_engine(tmp_path, monkeypatch)
    deferred = _admission_deferral()
    original = engine.github.get_issue_dispatch_snapshot_strict
    observed = 0

    def read(*args, **kwargs):
        nonlocal observed
        observed += 1
        if observed == refused_read:
            if wrapped:
                raise ParentOperationalError("Native target evidence unavailable") from deferred
            raise deferred
        return original(*args, **kwargs)

    monkeypatch.setattr(engine.github, "get_issue_dispatch_snapshot_strict", read)
    with patch.object(engine, "_process_single_candidate_reserved") as provider:
        result = engine._process_single_candidate_unified("owner/repo", Candidate("issue", dict(issue), 0), engine.config)
    assert observed == refused_read
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED and not result.success, result
    assert result.refill_retry_required and deferred.reason in result.target_reason
    identity = WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue))
    obligation = store.get(identity)
    assert obligation.reason is PendingReason.ADMISSION_DEFERRED and obligation.not_before >= deferred.retry_at
    assert obligation.unfinished_effects == (ISSUE_PROCESSING_REFRESH_EFFECT, ISSUE_PROCESSING_STAGE)
    assert obligation.throttle_attempts == 0
    provider.assert_not_called()


@pytest.mark.parametrize("boundary", ["direct", "refill"])
def test_native_target_transport_throttle_is_retained_across_intake_origins(tmp_path, monkeypatch, boundary):
    engine, store, issue = _native_pending_engine(tmp_path, monkeypatch)
    github = engine.github
    github.get_open_entities_strict.return_value = OpenGitHubEntities(issues=[OpenGitHubIssue(7)])
    github.get_issue_details.side_effect = lambda raw: dict(raw)
    error = _github_error(GitHubApiOutcome.PRIMARY_THROTTLED, retry_after=90)
    # Refill first enumerates the open target before attempting dispatch.
    replies = [dict(issue), error] if boundary == "refill" else [error]
    monkeypatch.setattr(github, "get_issue_dispatch_snapshot_strict", MagicMock(side_effect=replies))
    with patch.object(engine, "_process_single_candidate_reserved") as provider:
        if boundary == "refill":
            assert not asyncio.run(engine._refill_normal_implementation_slots("owner/repo"))
        else:
            result = engine._process_single_candidate_unified("owner/repo", Candidate("issue", dict(issue), 0), engine.config)
            assert result.target_outcome is ExplicitTargetOutcome.DEFERRED and not result.success
    retained = store.get(WorkIdentity("owner/repo", "issue:7", ISSUE_PROCESSING_STAGE, _issue_content_revision(issue)))
    assert retained.reason is PendingReason.THROTTLED and retained.throttle_attempts == 1
    assert retained.not_before > time.time()
    provider.assert_not_called()


@pytest.mark.parametrize("retained_owner", [False, True])
def test_changed_native_identity_never_dispatches_an_adopted_revision(tmp_path, monkeypatch, retained_owner):
    engine, store, issue = _native_pending_engine(tmp_path, monkeypatch)
    slots = engine.implementation_slots
    owner = ImplementationOwner("issue", 7)
    if retained_owner:
        execution = slots.start_execution(owner)
        assert slots.record_provider_session(owner, "earlier-provider")
        slots.finish_execution(owner, execution)
    issue["id"] += 1
    with patch.object(engine, "_process_single_candidate_reserved") as provider:
        result = engine._process_single_candidate_unified("owner/repo", Candidate("issue", dict(issue), 0), engine.config)
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED and not result.success, result
    assert "identified" in result.target_reason
    assert not store.all_pending()
    assert slots.has_provider_sessions(owner) is retained_owner
    provider.assert_not_called()
