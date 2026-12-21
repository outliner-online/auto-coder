import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig, ExplicitTargetOutcome
from auto_coder.automation_engine import CODEX_RETRY_HANDOFF_EFFECT, AutomationEngine
from auto_coder.cloud_manager import CloudManager, CloudTaskBinding
from auto_coder.cloud_run import CloudRun, CloudRunRepository
from auto_coder.codex_cloud_client import CodexSubmissionOutcome, CodexSubmissionResult
from auto_coder.codex_retry_reconciliation import CodexRetryReconciler
from auto_coder.github_pending_work import PendingWorkStore, WorkIdentity
from auto_coder.implementation_retirement import (
    ContinuingObligations,
    ImplementationPRObservation,
    ImplementationRetirementObservation,
    ProviderSessionObservation,
    PRTerminalState,
    RetirementStatus,
    SessionTerminalState,
)
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_dispatch import CandidateHandoff, DispatchOutcome, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_local_job import IssueLocalJobAdapter
from auto_coder.issue_processor import (
    _acknowledge_retry_projection,
    _dispatch_issue_candidates,
    _process_issue_codex_cloud_mode,
)
from auto_coder.issue_stage_routing import ImplementationRetryRequest, IssueStageRoutingStore
from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore, LocalJobStoreUnavailable, PRRepairAdmission
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.local_pr_repair_recovery import LOCAL_PR_REPAIR_FINALIZATION_EFFECT, finalization_identity, rediscover_pr_repair_finalizations
from auto_coder.local_review_repair import LocalReviewRepairStore
from auto_coder.retry_dispatch import RetryDispatchRepository
from auto_coder.util.gh_cache import GitHubClient, OpenGitHubEntities
from auto_coder.util.github_request_outcome import GitHubApiOutcome
from tests.issue_execution_support import invoke_adopted

from .specification_repository_fakes import bind_specification_pair
from .test_local_issue_owner_recovery import retained_result
from .test_pending_work_resumption import _github_error


def _reconciler(engine: AutomationEngine) -> CodexRetryReconciler:
    return CodexRetryReconciler(
        "owner/repo",
        engine._get_implementation_slots("owner/repo"),
        lambda request_id, issue_number: engine._schedule_codex_retry_handoff("owner/repo", request_id, issue_number),
    )


def _authority(request_id: str = "request-1", attempt_id: str = "logical-1") -> ImplementationRetryRequest:
    del attempt_id
    routing = IssueStageRoutingStore(Path.home() / ".auto-coder" / "issue-stage-routing.sqlite3")
    existing = routing.retry_request(request_id)
    if existing is not None:
        return existing
    routing.accept_retry_request(request_id, "owner/repo", 2223, "generation-7")
    predecessor = CloudManager("owner/repo").read_bindings_strict().get("2223")
    routing.capture_retry_predecessor(
        request_id,
        predecessor.provider if predecessor else None,
        predecessor.task_id if predecessor else None,
        predecessor.backend_name if predecessor else None,
    )
    return routing.mark_retry_owned(request_id, f"execution-{request_id}")


def accepted_retry_authority(authority, monkeypatch, config, numeric=5):
    from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair
    from tests.issue_execution_support import admitted_cloud_run

    repo = authority.repository
    number = authority.target_number
    branch = config["base_branch"]
    spec = config.get("specification_repository", "owner/spec")
    spec_branch = config.get("specification_branch", "planning")
    pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity(repo, 1, branch), ResolvedRepositoryIdentity(spec, 2, spec_branch), spec)
    source = CloudRun(repo, number, numeric, "codex-cloud", backend_name="codex-alias", launch_identity=authority.request_id, publication_head_ref=config.get("publication_head_ref", ""), publication_head_repository=repo)
    native, run = admitted_cloud_run(source, pair=pair, attempt=authority.attempt_id)
    monkeypatch.setattr(GitHubClient, "get_instance", staticmethod(lambda: native))
    return {**config, **{key: getattr(run, key) for key in ("adoption_id", "implementation_attempt", "implementation_incarnation", "publication_head_repository", "publication_head_ref", "specification_repository", "specification_branch")}}


def retry_controller_github(github=None):
    """Expose the accepted cloud Issue on the same authenticated client used by the restarted controller."""
    native = GitHubClient.get_instance()
    if github is None:
        github = MagicMock()
    prior_api = github.api_for.side_effect

    def read_api(repo, **kwargs):
        if prior_api is not None and repo != native.pair.specification.canonical_name:
            return prior_api(repo, **kwargs)
        return native.api_for(repo, **kwargs)

    github.api_for.side_effect = read_api
    for method in ("get_issue_dispatch_snapshot_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict", "get_parent_issue_details_strict"):
        prior = getattr(github, method).side_effect

        def read(repo, number, *, fresh=False, method=method, prior=prior):
            if number == native.number or prior is None:
                return getattr(native, method)(repo, number, fresh=fresh)
            return prior(repo, number, fresh=fresh)

        getattr(github, method).side_effect = read
    return github


def accepted_retry_run(authority, monkeypatch, run):
    from dataclasses import replace

    config = {"base_branch": run.base_branch or "main"}
    if run.publication_head_ref:
        config["publication_head_ref"] = run.publication_head_ref
    fields = accepted_retry_authority(authority, monkeypatch, config, run.attempt)
    return replace(run, launch_identity=run.launch_identity or authority.request_id, **fields)


def _dispatch(authority: ImplementationRetryRequest, backend: str = "codex-alias", branch: str = "main") -> list[str]:
    config = AutomationConfig()
    config.MAIN_BRANCH = branch
    from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair
    from auto_coder.specification_work_state import WorkStateStore
    from tests.issue_execution_support import adopt_issue

    current = WorkStateStore().work("owner/repo", 2223).adopted
    fixed = current.pair if current else ResolvedSpecificationPair(ResolvedRepositoryIdentity("owner/repo", 1, branch), ResolvedRepositoryIdentity("owner/spec", 2, "planning"), "owner/spec")
    native = adopt_issue("owner/repo", 2223, pair=fixed).github
    with (
        patch("auto_coder.util.gh_cache.GitHubClient.get_instance", return_value=native),
        patch("auto_coder.issue_processor.get_current_attempt", return_value=4),
        patch("auto_coder.issue_processor.increment_attempt", return_value=5),
        patch("auto_coder.issue_processor.get_commit_log", return_value=""),
    ):
        return invoke_adopted(
            _process_issue_codex_cloud_mode,
            "owner/repo",
            {"specification_repository": "owner/spec", "specification_branch": "planning", "number": 2223, "title": "Retry safely", "body": "", "labels": []},
            config,
            MagicMock(),
            backend,
            retry_authority=authority,
        )


def test_controller_confirms_accepted_receipt_only_after_slot_membership(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    handoff = store.allocate_numeric_attempt(authority.request_id, [4])
    assert handoff.numeric_attempt == 5
    store.record_outcome(authority.request_id, "accepted", external_id="task-joined", tracking_complete=True)
    store.mark_tracking_complete(authority.request_id)
    CloudRunRepository("owner/repo").save(accepted_retry_run(authority, monkeypatch, CloudRun("owner/repo", 2223, 5, "codex-cloud", task_id="task-joined", backend_name="codex-alias")))
    assert CloudManager("owner/repo").add_session(2223, "task-joined", "codex-cloud", "codex-alias")
    slots = ImplementationSlotRepository("owner/repo", 2)
    assert slots.reserve(ImplementationOwner("issue", 2223))
    engine = AutomationEngine(MagicMock(), config=AutomationConfig())
    engine.implementation_slots = slots

    outcome, reason = _reconciler(engine).reconcile(authority.request_id)
    replay_outcome, _ = _reconciler(engine).reconcile(authority.request_id)

    assert outcome is ExplicitTargetOutcome.SUCCESS
    assert replay_outcome is ExplicitTargetOutcome.SUCCESS
    assert "phase=accepted-current" in reason
    assert slots.has_provider_sessions(ImplementationOwner("issue", 2223))
    confirmed = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert confirmed is not None
    assert confirmed.handoff_complete is True


def test_controller_reconstructs_missing_owner_without_starting_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    store.allocate_numeric_attempt(authority.request_id, [4])
    store.record_outcome(authority.request_id, "accepted", external_id="task-unjoined", tracking_complete=True)
    store.mark_tracking_complete(authority.request_id)
    CloudRunRepository("owner/repo").save(accepted_retry_run(authority, monkeypatch, CloudRun("owner/repo", 2223, 5, "codex-cloud", task_id="task-unjoined", backend_name="codex-alias")))
    assert CloudManager("owner/repo").add_session(2223, "task-unjoined", "codex-cloud", "codex-alias")
    engine = AutomationEngine(MagicMock(), config=AutomationConfig())
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 2)

    outcome, reason = _reconciler(engine).reconcile(authority.request_id)
    replay_outcome, _ = _reconciler(engine).reconcile(authority.request_id)

    assert outcome is ExplicitTargetOutcome.SUCCESS
    assert replay_outcome is ExplicitTargetOutcome.SUCCESS
    assert "phase=accepted-current" in reason
    owner = ImplementationOwner("issue", 2223)
    snapshot = engine.implementation_slots.snapshot()
    restored = next(item for item in snapshot.owners if item.owner == owner)
    assert restored.provider_sessions == ("task-unjoined",)
    assert restored.executions == ()
    assert snapshot.normal_usage == 1
    assert snapshot.normal_available == 1
    unfinished = RetryDispatchRepository("owner/repo").list_unfinished_accepted()
    assert unfinished == ()
    completed = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert completed is not None
    assert completed.tracking_complete is True
    assert completed.handoff_complete is True


def test_missing_owner_recovery_counts_over_limit_and_preserves_existing_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    store.allocate_numeric_attempt(authority.request_id, [4])
    store.record_outcome(authority.request_id, "accepted", external_id="task-over-limit", tracking_complete=True)
    store.mark_tracking_complete(authority.request_id)
    CloudRunRepository("owner/repo").save(accepted_retry_run(authority, monkeypatch, CloudRun("owner/repo", 2223, 5, "codex-cloud", task_id="task-over-limit", backend_name="codex-alias")))
    assert CloudManager("owner/repo").add_session(2223, "task-over-limit", "codex-cloud", "codex-alias")
    slots = ImplementationSlotRepository("owner/repo", 1)
    unrelated = ImplementationOwner("issue", 99)
    assert slots.reserve(unrelated)
    engine = AutomationEngine(MagicMock(), config=AutomationConfig())
    engine.implementation_slots = slots

    outcome, _ = _reconciler(engine).reconcile(authority.request_id)

    assert outcome is ExplicitTargetOutcome.SUCCESS
    snapshot = slots.snapshot()
    assert {item.owner for item in snapshot.owners} == {unrelated, ImplementationOwner("issue", 2223)}
    assert snapshot.normal_usage == 2
    assert snapshot.normal_available == 0
    assert slots.active_execution_ids(ImplementationOwner("issue", 2223)) == ()


@pytest.mark.parametrize(
    "retained_url",
    [
        "https://chatgpt.com/remote/task_e_Recovered8",
        "https://chatgpt.com/codex/tasks/task_e_Recovered8",
        "https://chatgpt.com/codex/cloud/tasks/task_e_Recovered8",
        "",
    ],
)
@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_controller_recovers_missing_receipt_from_owned_request_and_accepted_run(mock_client_type, retained_url, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    run = CloudRun(
        "owner/repo",
        2223,
        5,
        "codex-cloud",
        task_id="task_e_Recovered8",
        backend_name="codex-original",
        environment_id="environment-original",
        base_branch="original-base",
        submission_outcome="accepted",
        task_url=retained_url,
        launch_identity=authority.request_id,
    )
    CloudRunRepository("owner/repo").save(accepted_retry_run(authority, monkeypatch, run))
    assert CloudManager("owner/repo").add_session(2223, run.task_id, run.provider, run.backend_name)
    slots = ImplementationSlotRepository("owner/repo", 2)
    assert slots.reserve(ImplementationOwner("issue", 2223))
    engine = AutomationEngine(MagicMock(), config=AutomationConfig())
    engine.implementation_slots = slots

    outcome, reason = _reconciler(engine).reconcile(authority.request_id)

    mock_client_type.assert_not_called()
    assert outcome is ExplicitTargetOutcome.SUCCESS
    assert "R=request-1" in reason
    recovered = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert recovered is not None
    assert (
        recovered.request_id,
        recovered.attempt_id,
        recovered.generation,
        recovered.numeric_attempt,
        recovered.external_id,
        recovered.external_url,
        recovered.backend_name,
        recovered.environment_id,
        recovered.creation_id,
        recovered.handoff_complete,
    ) == (
        authority.request_id,
        authority.attempt_id,
        authority.generation,
        5,
        "task_e_Recovered8",
        "https://chatgpt.com/remote/task_e_Recovered8",
        run.backend_name,
        run.environment_id,
        authority.ownership_reference,
        True,
    )


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_run_mismatch_schedules_live_handoff_and_next_turn_repairs(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    store.allocate_numeric_attempt(authority.request_id, [4])
    store.record_outcome(authority.request_id, "accepted", external_id="task-live", tracking_complete=True)
    store.mark_tracking_complete(authority.request_id)
    slots = ImplementationSlotRepository("owner/repo", 2)
    assert slots.reserve(ImplementationOwner("issue", 2223))
    engine = AutomationEngine(retry_controller_github(), config=AutomationConfig())
    engine.implementation_slots = slots
    pending = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: pending)

    outcome, reason = _reconciler(engine).reconcile(authority.request_id)

    assert outcome is ExplicitTargetOutcome.DEFERRED
    assert "boundary=cloud-run" in reason
    assert "retained environment/base provenance is incomplete" in reason
    obligations = pending.all_pending()
    assert len(obligations) == 1
    incomplete = store.get(authority.request_id)
    assert incomplete is not None
    assert (incomplete.tracking_complete, incomplete.projection_disposition, incomplete.handoff_complete) == (
        True,
        "accepted-tracking-incomplete",
        False,
    )
    assert obligations[0].unfinished_effects == (CODEX_RETRY_HANDOFF_EFFECT,)
    run = CloudRun(
        "owner/repo",
        2223,
        5,
        "codex-cloud",
        task_id="task-live",
        backend_name="codex-alias",
        environment_id="environment-original",
        base_branch="main",
        submission_outcome="accepted",
    )
    CloudRunRepository("owner/repo").save(accepted_retry_run(authority, monkeypatch, run))
    assert CloudManager("owner/repo").add_session(2223, run.task_id, run.provider, run.backend_name)

    engine._bind_pending_work_scheduler("owner/repo")

    async def dispatch_pending():
        assert engine.pending_work_scheduler is not None
        await engine.pending_work_scheduler._dispatch_due()
        await asyncio.gather(*tuple(engine.pending_work_scheduler._tasks))

    asyncio.run(dispatch_pending())

    assert pending.get(obligations[0].identity) is None
    completed = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert completed is not None
    assert (completed.projection_disposition, completed.handoff_complete) == ("accepted-current", True)
    mock_client_type.return_value.submit_task.assert_not_called()


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_startup_rediscovers_unfinished_receipt_through_ordinary_scheduler(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    dispatch = RetryDispatchRepository("owner/repo")
    dispatch.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    dispatch.allocate_numeric_attempt(authority.request_id, [4])
    dispatch.record_outcome(authority.request_id, "accepted", external_id="task-startup", tracking_complete=True)
    dispatch.mark_tracking_complete(authority.request_id)
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            authority,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                task_id="task-startup",
                backend_name="codex-alias",
                environment_id="environment-startup",
                base_branch="main",
                submission_outcome="accepted",
                launch_identity=authority.request_id,
            ),
        )
    )
    assert CloudManager("owner/repo").add_session(2223, "task-startup", "codex-cloud", "codex-alias")

    # Reopen every durable authority behind a fresh production controller.
    pending = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: pending)
    github = retry_controller_github()
    github.get_open_entities_strict.return_value = OpenGitHubEntities()
    engine = AutomationEngine(github, config=AutomationConfig())
    engine.pending_work_scheduler = None
    process_candidate = MagicMock()
    monkeypatch.setattr(engine, "_process_single_candidate", process_candidate)
    monkeypatch.setattr(engine, "_producer_loop", lambda repo: asyncio.Event().wait())
    monkeypatch.setattr("auto_coder.automation_engine.install_asyncio_diagnostics", lambda loop: None)
    monkeypatch.setattr("auto_coder.automation_engine.get_health_monitor", MagicMock())

    async def run_until_reconciled():
        task = asyncio.create_task(engine.start_automation("owner/repo", concurrency=1))
        for _ in range(300):
            current = RetryDispatchRepository("owner/repo").get(authority.request_id)
            if current is not None and current.handoff_complete and not pending.all_pending():
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run_until_reconciled())

    completed = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert completed is not None and completed.handoff_complete
    assert completed.projection_disposition == "accepted-current"
    owner = ImplementationOwner("issue", 2223)
    reopened_slots = ImplementationSlotRepository("owner/repo", 2)
    assert reopened_slots.active_execution_ids(owner) == ()
    assert reopened_slots.has_provider_sessions(owner)
    assert pending.all_pending() == []
    process_candidate.assert_not_called()
    mock_client_type.return_value.submit_task.assert_not_called()


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_startup_rediscovery_preserves_retained_retry_deadline(mock_client_type, tmp_path, monkeypatch):
    """REQ-004: startup discovery must not rearm retained pending work."""
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority("request-retained-deadline")
    dispatch = RetryDispatchRepository("owner/repo")
    dispatch.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    dispatch.allocate_numeric_attempt(authority.request_id, [4])
    dispatch.record_outcome(authority.request_id, "accepted", external_id="task-retained-deadline", tracking_complete=True)
    dispatch.mark_tracking_complete(authority.request_id)
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            authority,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                task_id="task-retained-deadline",
                backend_name="codex-alias",
                environment_id="environment-retained-deadline",
                base_branch="main",
                submission_outcome="accepted",
                launch_identity=authority.request_id,
            ),
        )
    )
    assert CloudManager("owner/repo").add_session(2223, "task-retained-deadline", "codex-cloud", "codex-alias")

    now = time.time()
    deadline = now + 3600
    identity = WorkIdentity("owner/repo", f"issue:2223:retry:{authority.request_id}", "codex-retry-handoff", authority.request_id)
    pending = PendingWorkStore(tmp_path / "pending.db")
    pending.schedule_reevaluation(identity, (CODEX_RETRY_HANDOFF_EFFECT,), now=now)
    retained = pending.defer(
        identity,
        _github_error(GitHubApiOutcome.PRIMARY_THROTTLED),
        (CODEX_RETRY_HANDOFF_EFFECT,),
        governor_deadline=deadline,
        now=now,
    )
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda _repository: pending)

    reconciliation_calls: list[str] = []
    original_reconcile = CodexRetryReconciler.reconcile

    def counted_reconcile(reconciler, request_id):
        reconciliation_calls.append(request_id)
        return original_reconcile(reconciler, request_id)

    monkeypatch.setattr(CodexRetryReconciler, "reconcile", counted_reconcile)
    github = retry_controller_github()
    github.get_open_entities_strict.return_value = OpenGitHubEntities()
    engine = AutomationEngine(github, config=AutomationConfig())
    producer_entered = asyncio.Event()

    async def producer(_repository):
        producer_entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(engine, "_producer_loop", producer)
    monkeypatch.setattr(engine, "_worker_loop", lambda *_args: asyncio.Event().wait())
    monkeypatch.setattr("auto_coder.automation_engine.install_asyncio_diagnostics", lambda _loop: None)
    monkeypatch.setattr("auto_coder.automation_engine.get_health_monitor", MagicMock())

    async def scenario():
        task = asyncio.create_task(engine.start_automation("owner/repo", concurrency=1))
        await asyncio.wait_for(producer_entered.wait(), 5)
        assert engine.pending_work_scheduler is not None
        clock = [now]
        engine.pending_work_scheduler._clock = lambda: clock[0]

        await engine.pending_work_scheduler._dispatch_due()
        await asyncio.gather(*tuple(engine.pending_work_scheduler._tasks))
        assert reconciliation_calls == []
        assert pending.get(identity) == retained

        clock[0] = deadline + 1
        await engine.pending_work_scheduler._dispatch_due()
        await asyncio.gather(*tuple(engine.pending_work_scheduler._tasks))
        assert reconciliation_calls == [authority.request_id]
        assert pending.get(identity) is None

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    completed = dispatch.get(authority.request_id)
    assert completed is not None and completed.handoff_complete
    mock_client_type.return_value.submit_task.assert_not_called()


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
@pytest.mark.usefixtures("admitted_specification_repository_pair")
def test_composed_startup_holds_admission_across_failed_enumeration_and_reopens_retained_state(mock_client_type, retained_result, tmp_path, monkeypatch):
    """REQ-006: exercise recovery ordering through the real engine entrypoint."""
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority("request-composed-startup")
    dispatch = RetryDispatchRepository("owner/repo")
    dispatch.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    dispatch.allocate_numeric_attempt(authority.request_id, [4])
    dispatch.record_outcome(authority.request_id, "accepted", external_id="task-composed", tracking_complete=True)
    dispatch.mark_tracking_complete(authority.request_id)
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            authority,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                task_id="task-composed",
                backend_name="codex-alias",
                environment_id="environment-composed",
                base_branch="main",
                submission_outcome="accepted",
                launch_identity=authority.request_id,
            ),
        )
    )
    assert CloudManager("owner/repo").add_session(2223, "task-composed", "codex-cloud", "codex-alias")

    retained_engine, slots, jobs, _owner, _execution, checkpoint, _remote, _snapshot = retained_result
    own_job = checkpoint.job_id

    def foreign_retained_result(repository: str, issue: int, attempt: str) -> str:
        owner, repo = repository.split("/", 1)
        identity = IssueAttemptIdentity(owner, repo, issue, attempt)
        guard = IssueDispatchGuard(tmp_path / f"{attempt}.sqlite3")
        assert guard.reserve(identity, CandidateHandoff("codex", "local")).admitted
        offer = LocalJobOffer(LocalJobKind.ISSUE_IMPLEMENTATION, repository, issue, attempt, "codex", "retained input")
        accepted = jobs.offer_issue(offer, identity, guard)
        assert accepted is not None
        bind_specification_pair(repository, issue, attempt)
        claim = jobs.claim(accepted.job_id, f"dead-owner-{attempt}")
        assert claim is not None and jobs.mark_provider_entered(claim)
        artifact = jobs.persist_result_artifact(claim, InvocationOutcome.COMPLETED, "ACTION_SUMMARY: retained")
        assert artifact is not None and jobs.record_result(claim, InvocationOutcome.COMPLETED, artifact.artifact_id)
        assert jobs.get(accepted.job_id).state is LocalJobState.RESULT_RECORDED
        return accepted.job_id

    foreign_job = foreign_retained_result("other/repo", 62, "foreign-retained")

    def entered_pr_job(repository: str, number: int, kind: LocalJobKind, owner: str, *, artifact: bool = False) -> str:
        offer = LocalJobOffer(kind, repository, number, f"pr-attempt-{number}", "codex", "retained PR input")
        admission = PRRepairAdmission(
            repository,
            "feature",
            f"{number:040x}",
            repository,
            "main",
            f"{number + 1:040x}",
            "ci_failure" if kind is LocalJobKind.PR_CI_FAILURE else "merge_conflict",
            f"evidence-{number}",
            f"upstream-{number}",
            (f"check-{number}",) if kind is LocalJobKind.PR_CI_FAILURE else (),
            True,
            True,
            True,
            True,
            kind is LocalJobKind.PR_MERGE_CONFLICT,
            kind is LocalJobKind.PR_CI_FAILURE,
        )
        accepted = jobs.offer_pr_repair(offer, admission, LocalReviewRepairStore(tmp_path / f"review-{number}.sqlite3"))
        assert accepted is not None
        claim = jobs.claim(accepted.job_id, owner)
        assert claim is not None and jobs.mark_provider_entered(claim)
        if artifact:
            result = jobs.persist_result_artifact(claim, InvocationOutcome.COMPLETED, "retained exact result")
            assert result is not None
        return accepted.job_id

    live_pr_job = entered_pr_job("owner/repo", 70, LocalJobKind.PR_CI_FAILURE, "live-owner")
    unknown_pr_job = entered_pr_job("owner/repo", 71, LocalJobKind.PR_MERGE_CONFLICT, "unknown-owner")
    dead_pr_job = entered_pr_job("owner/repo", 72, LocalJobKind.PR_CI_FAILURE, "dead-owner", artifact=True)
    foreign_pr_job = entered_pr_job("other/repo", 73, LocalJobKind.PR_MERGE_CONFLICT, "dead-owner")
    reopened = LocalJobStore(jobs.path)
    local_scan_entered = Event()
    release_local_scan = Event()
    strict_scans = 0
    original_strict_discovery = reopened.discover_unsettled_strict

    def temporarily_unavailable_local_jobs():
        nonlocal strict_scans
        strict_scans += 1
        if strict_scans == 1:
            local_scan_entered.set()
            assert release_local_scan.wait(5)
            raise LocalJobStoreUnavailable("temporary local-job read failure")
        return original_strict_discovery()

    monkeypatch.setattr(reopened, "discover_unsettled_strict", temporarily_unavailable_local_jobs)

    checkpoint_entered = Event()
    release_checkpoint = Event()
    enumeration_calls = 0

    class CheckpointGithub(MagicMock):
        def get_open_entities_strict(self, repository):
            nonlocal enumeration_calls
            enumeration_calls += 1
            if enumeration_calls == 1:
                raise _github_error(GitHubApiOutcome.PRIMARY_THROTTLED)
            checkpoint_entered.set()
            assert release_checkpoint.wait(5)
            return OpenGitHubEntities()

    github = retry_controller_github(retained_engine.github)
    github.get_open_entities_strict.side_effect = CheckpointGithub().get_open_entities_strict
    engine = AutomationEngine(github, config=AutomationConfig())
    engine.local_job_store = reopened
    engine.implementation_slots = slots
    scheduled_identities: list[tuple[str, int]] = []
    original_schedule = engine._schedule_codex_retry_handoff
    original_rediscover = engine._rediscover_codex_retry_handoff

    def record_schedule(repository: str, request_id: str, issue_number: int) -> None:
        scheduled_identities.append((request_id, issue_number))
        original_schedule(repository, request_id, issue_number)

    def record_rediscovery(repository: str, request_id: str, issue_number: int) -> None:
        scheduled_identities.append((request_id, issue_number))
        original_rediscover(repository, request_id, issue_number)

    monkeypatch.setattr(engine, "_schedule_codex_retry_handoff", record_schedule)
    monkeypatch.setattr(engine, "_rediscover_codex_retry_handoff", record_rediscovery)
    pending = PendingWorkStore(tmp_path / "pending.db")
    # Presentation recovery is permitted before enumeration completes, but an
    # obsolete adoption cannot produce effects or enter implementation admission.
    from auto_coder.managed_readiness_projection import ManagedReadinessHandler

    readiness_identity = WorkIdentity("owner/repo", "issue:2223", "managed-readiness-projection", "obsolete-readiness-generation")
    foreign_readiness = WorkIdentity("other/repo", "issue:2223", "managed-readiness-projection", "obsolete-readiness-generation")
    pending.ensure_reevaluation(readiness_identity, ("project-implementation-ready",))
    foreign_readiness_before = pending.ensure_reevaluation(foreign_readiness, ("project-implementation-ready",))
    readiness_checked = Event()
    readiness_entries = []
    original_readiness_dispatch = ManagedReadinessHandler.dispatch

    def record_readiness_dispatch(handler, obligation):
        readiness_entries.append(obligation.identity)
        result = original_readiness_dispatch(handler, obligation)
        if obligation.identity == readiness_identity:
            readiness_checked.set()
        return result

    monkeypatch.setattr(ManagedReadinessHandler, "dispatch", record_readiness_dispatch)
    dead = reopened.get(dead_pr_job)
    assert dead is not None
    finalization = finalization_identity("owner/repo", dead_pr_job, dead.execution_incarnation)
    retained_deadline = pending.defer(
        finalization,
        _github_error(GitHubApiOutcome.PRIMARY_THROTTLED),
        (LOCAL_PR_REPAIR_FINALIZATION_EFFECT,),
        governor_deadline=time.time() + 300,
    )
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda _repository: pending)
    monkeypatch.setattr("auto_coder.automation_engine.install_asyncio_diagnostics", lambda _loop: None)
    monkeypatch.setattr("auto_coder.automation_engine.get_health_monitor", MagicMock())
    monkeypatch.setattr(engine, "_enqueue_pending_invalidations", AsyncMock())
    monkeypatch.setattr(engine, "_get_authoritative_parent_number", lambda *_args: None)

    def provider_reentry_forbidden(*_args, **_kwargs):
        raise AssertionError("retained local result must not re-enter the provider")

    monkeypatch.setattr(IssueLocalJobAdapter, "invoke", provider_reentry_forbidden)
    monkeypatch.setattr("auto_coder.local_ci_repair_job.LocalCIRepairJobAdapter.invoke", provider_reentry_forbidden)
    monkeypatch.setattr("auto_coder.local_conflict_repair_job.LocalConflictRepairJobAdapter.invoke", provider_reentry_forbidden)
    monkeypatch.setattr(
        "auto_coder.pr_repair_finalizer.PRRepairJobFinalizer.resume_all",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("startup must not bypass retained publication backpressure")),
    )
    monkeypatch.setattr(
        "auto_coder.local_job_runner.runner_owner_alive",
        lambda owner: True if owner == "live-owner" else None if owner == "unknown-owner" else False,
    )

    producer_entered = asyncio.Event()
    worker_entries = 0

    async def producer(_repository):
        producer_entered.set()
        await asyncio.Event().wait()

    async def worker(*_args):
        nonlocal worker_entries
        worker_entries += 1
        await asyncio.Event().wait()

    monkeypatch.setattr(engine, "_producer_loop", producer)
    monkeypatch.setattr(engine, "_worker_loop", worker)

    issue_poll_count = 0
    original_poll = LocalJobRunner.poll

    def counted_poll(runner):
        nonlocal issue_poll_count
        if LocalJobKind.ISSUE_IMPLEMENTATION in runner.adapters:
            issue_poll_count += 1
        return original_poll(runner)

    monkeypatch.setattr(LocalJobRunner, "poll", counted_poll)

    async def scenario():
        task = asyncio.create_task(engine.start_automation("owner/repo", concurrency=1))
        assert await asyncio.to_thread(local_scan_entered.wait, 5)
        assert not producer_entered.is_set()
        assert worker_entries == 0
        assert issue_poll_count == 0
        release_local_scan.set()
        assert await asyncio.to_thread(checkpoint_entered.wait, 5)
        assert strict_scans >= 2
        assert enumeration_calls == 2
        assert await asyncio.to_thread(readiness_checked.wait, 2)
        assert readiness_entries == [readiness_identity]
        assert pending.get(foreign_readiness) == foreign_readiness_before
        github.add_labels.assert_not_called()
        github.remove_labels.assert_not_called()
        assert not producer_entered.is_set()
        assert worker_entries == 0
        assert issue_poll_count == 0
        settled = reopened.get(own_job)
        assert settled is not None and settled.state is LocalJobState.SETTLED
        publication = tuple(reopened.get_effect(own_job, settled.execution_incarnation, name) for name in ("commit", "push", "pr", "association"))
        assert all(effect is not None and effect.state == "completed" for effect in publication)
        assert reopened.get(foreign_job).state is LocalJobState.RESULT_RECORDED
        assert reopened.get(live_pr_job).state is LocalJobState.RUNNING
        assert reopened.get(unknown_pr_job).state is LocalJobState.RUNNING
        assert reopened.get(dead_pr_job).state in {LocalJobState.RESULT_RECORDED, LocalJobState.DOWNSTREAM_EFFECTS_PENDING}
        assert reopened.get(foreign_pr_job).state is LocalJobState.RUNNING
        rediscover_pr_repair_finalizations("owner/repo", reopened, pending)
        rediscover_pr_repair_finalizations("owner/repo", reopened, pending)
        preserved = pending.get(finalization)
        assert preserved is not None
        assert preserved.not_before == retained_deadline.not_before
        assert preserved.throttle_attempts == retained_deadline.throttle_attempts
        assert engine.pending_work_scheduler is not None
        assert set(engine.pending_work_scheduler._handlers) == {
            "startup-reconciliation",
            "pr-processing",
            "specification-intake",
            "codex-retry-handoff",
            "managed-readiness-projection",
            "local-pr-repair-finalization",
        }
        assert scheduled_identities == [(authority.request_id, 2223)]

        # Repeating the same recovery turn retains one durable identity rather
        # than manufacturing a second effect or executor registration.
        engine._schedule_codex_retry_handoff("owner/repo", authority.request_id, 2223)
        engine._schedule_codex_retry_handoff("owner/repo", authority.request_id, 2223)
        matching = [item for item in pending.all_pending() if item.identity.revision == authority.request_id]
        assert len(matching) <= 1
        assert scheduled_identities == [(authority.request_id, 2223)] * 3
        assert len(set(scheduled_identities)) == 1
        if matching:
            assert matching[0].unfinished_effects == (CODEX_RETRY_HANDOFF_EFFECT,)
        assert len(engine.pending_work_scheduler._handlers) == 6

        release_checkpoint.set()
        await asyncio.wait_for(producer_entered.wait(), 5)
        for _ in range(300):
            # The handler records completion before the scheduler acknowledges
            # the obligation. Observe both commits within the same deadline.
            if issue_poll_count and RetryDispatchRepository("owner/repo").get(authority.request_id).handoff_complete and not any(item.identity.revision == authority.request_id for item in pending.all_pending()):
                break
            await asyncio.sleep(0.01)
        assert worker_entries == 2
        assert pending.get(foreign_readiness) == foreign_readiness_before
        github.add_labels.assert_not_called()
        github.remove_labels.assert_not_called()
        assert issue_poll_count > 0
        settled_after = reopened.get(own_job)
        assert settled_after is not None and settled_after.state is LocalJobState.SETTLED
        assert tuple(reopened.get_effect(own_job, settled_after.execution_incarnation, name) for name in ("commit", "push", "pr", "association")) == publication
        assert reopened.get(foreign_job).state is LocalJobState.RESULT_RECORDED
        completed = RetryDispatchRepository("owner/repo").get(authority.request_id)
        assert completed is not None and completed.handoff_complete
        assert len([item for item in pending.all_pending() if item.identity.revision == authority.request_id]) == 0
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    mock_client_type.return_value.submit_task.assert_not_called()


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_pending_reconciliation_cannot_reclaim_pointer_after_newer_acceptance_at_confirmation(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    first = _authority("request-1")
    dispatch = RetryDispatchRepository("owner/repo")
    dispatch.claim(first, "codex-cloud", "codex-alias", accepted_retry_authority(first, monkeypatch, {"base_branch": "main"}))
    dispatch.allocate_numeric_attempt(first.request_id, [4])
    dispatch.record_outcome(first.request_id, "accepted", external_id="task-first")
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            first,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                task_id="task-first",
                backend_name="codex-alias",
                environment_id="environment-first",
                base_branch="main",
                submission_outcome="accepted",
                launch_identity=first.request_id,
            ),
        )
    )
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, "task-first", "codex-cloud", "codex-alias")
    pending = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: pending)
    slots = ImplementationSlotRepository("owner/repo", 2)
    engine = AutomationEngine(retry_controller_github(), config=AutomationConfig())
    engine.implementation_slots = slots
    engine._schedule_codex_retry_handoff("owner/repo", first.request_id, 2223)
    engine._bind_pending_work_scheduler("owner/repo")

    original_restore = slots.restore_accepted_retry_session
    restore_calls = 0

    def accept_newer_at_confirmation(owner, **kwargs):
        nonlocal restore_calls
        restore_calls += 1
        if restore_calls == 2:
            newer = _authority("request-2")
            dispatch.claim(newer, "codex-cloud", "codex-alias", {"base_branch": "main"})
            dispatch.allocate_numeric_attempt(newer.request_id, [5])
            dispatch.record_outcome(newer.request_id, "accepted", external_id="task-newer")
            assert manager.add_session(2223, "task-newer", "codex-cloud", "codex-alias")
        return original_restore(owner, **kwargs)

    monkeypatch.setattr(slots, "restore_accepted_retry_session", accept_newer_at_confirmation)

    async def dispatch_pending():
        assert engine.pending_work_scheduler is not None
        await engine.pending_work_scheduler._dispatch_due()
        await asyncio.gather(*tuple(engine.pending_work_scheduler._tasks))

    asyncio.run(dispatch_pending())

    first_after = RetryDispatchRepository("owner/repo").get(first.request_id)
    assert first_after is not None
    assert (first_after.projection_disposition, first_after.handoff_complete) == (
        "accepted-historical",
        True,
    )
    assert manager.read_bindings_strict()["2223"] == CloudTaskBinding("codex-cloud", "task-newer", "codex-alias")
    owner = ImplementationOwner("issue", 2223)
    assert slots.active_execution_ids(owner) == ()
    assert slots.has_provider_sessions(owner)
    assert pending.all_pending() == []
    mock_client_type.return_value.submit_task.assert_not_called()


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_pending_reconciliation_retries_failed_handoff_persistence(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    dispatch = RetryDispatchRepository("owner/repo")
    dispatch.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    dispatch.allocate_numeric_attempt(authority.request_id, [4])
    dispatch.record_outcome(authority.request_id, "accepted", external_id="task-persistence")
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            authority,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                task_id="task-persistence",
                backend_name="codex-alias",
                environment_id="environment-persistence",
                base_branch="main",
                submission_outcome="accepted",
                launch_identity=authority.request_id,
            ),
        )
    )
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, "task-persistence", "codex-cloud", "codex-alias")
    pending = PendingWorkStore(tmp_path / "pending.db")
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: pending)
    engine = AutomationEngine(retry_controller_github(), config=AutomationConfig())
    engine._schedule_codex_retry_handoff("owner/repo", authority.request_id, 2223)
    engine._bind_pending_work_scheduler("owner/repo")

    original_complete = RetryDispatchRepository.mark_handoff_complete
    fail_once = True

    def transient_failure(self, request_id):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise OSError("handoff journal unavailable")
        return original_complete(self, request_id)

    monkeypatch.setattr(RetryDispatchRepository, "mark_handoff_complete", transient_failure)

    async def dispatch_pending():
        assert engine.pending_work_scheduler is not None
        await engine.pending_work_scheduler._dispatch_due()
        await asyncio.gather(*tuple(engine.pending_work_scheduler._tasks))

    asyncio.run(dispatch_pending())
    retained = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert retained is not None
    assert (retained.tracking_complete, retained.projection_disposition, retained.handoff_complete) == (
        True,
        "accepted-tracking-incomplete",
        False,
    )
    obligations = pending.all_pending()
    assert len(obligations) == 1
    assert obligations[0].unfinished_effects == (CODEX_RETRY_HANDOFF_EFFECT,)

    asyncio.run(dispatch_pending())

    completed = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert completed is not None
    assert (completed.projection_disposition, completed.handoff_complete) == (
        "accepted-current",
        True,
    )
    assert manager.read_bindings_strict()["2223"] == CloudTaskBinding("codex-cloud", "task-persistence", "codex-alias")
    assert pending.all_pending() == []
    mock_client_type.return_value.submit_task.assert_not_called()


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_pending_reconciliation_preserves_exact_retired_session_history(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    dispatch = RetryDispatchRepository("owner/repo")
    dispatch.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    dispatch.allocate_numeric_attempt(authority.request_id, [4])
    dispatch.record_outcome(authority.request_id, "accepted", external_id="task-retired")
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            authority,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                task_id="task-retired",
                backend_name="codex-alias",
                environment_id="environment-retired",
                base_branch="main",
                submission_outcome="accepted",
                launch_identity=authority.request_id,
            ),
        )
    )
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, "unrelated-current", "codex-cloud", "other-backend")
    owner = ImplementationOwner("issue", 2223)
    slots = ImplementationSlotRepository("owner/repo", 2)
    with slots.serialize(owner):
        assert (
            slots.restore_accepted_retry_session(
                owner,
                request_id=authority.request_id,
                attempt_id=authority.attempt_id,
                generation=authority.generation,
                acquisition_reference=authority.ownership_reference,
                session_id="task-retired",
            )
            == "restored"
        )
    assert slots.record_implementation_pr(owner, 91)
    incarnation = slots.owner_incarnation(owner)
    revision = slots.owner_activity_revision(owner)
    assert incarnation is not None and revision is not None
    retirement = slots.retire_owner(
        ImplementationRetirementObservation(
            repository="owner/repo",
            owner=owner,
            reservation_incarnation=incarnation,
            activity_revision=revision,
            implementation_prs=(ImplementationPRObservation(91, PRTerminalState.CLOSED),),
            provider_sessions=(
                ProviderSessionObservation(
                    "task-retired",
                    "codex-cloud",
                    SessionTerminalState.ENDED,
                ),
            ),
            continuing_obligations=ContinuingObligations(),
        )
    )
    assert retirement.status is RetirementStatus.RELEASED

    pending_path = tmp_path / "pending.db"
    pending = PendingWorkStore(pending_path)
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repository: pending)
    restarted = AutomationEngine(retry_controller_github(), config=AutomationConfig())
    restarted.implementation_slots = ImplementationSlotRepository("owner/repo", 2)
    restarted._schedule_codex_retry_handoff("owner/repo", authority.request_id, 2223)
    restarted._bind_pending_work_scheduler("owner/repo")

    async def dispatch_pending():
        assert restarted.pending_work_scheduler is not None
        await restarted.pending_work_scheduler._dispatch_due()
        await asyncio.gather(*tuple(restarted.pending_work_scheduler._tasks))

    asyncio.run(dispatch_pending())

    retained = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert retained is not None
    assert (retained.projection_disposition, retained.handoff_complete) == (
        "accepted-historical",
        True,
    )
    assert manager.read_bindings_strict()["2223"] == CloudTaskBinding("codex-cloud", "unrelated-current", "other-backend")
    reopened_slots = ImplementationSlotRepository("owner/repo", 2)
    assert reopened_slots.active_owners() == ()
    assert reopened_slots.has_retired_session("task-retired")
    assert pending.all_pending() == []
    mock_client_type.return_value.submit_task.assert_not_called()


def test_daemon_reconstructs_run_and_promotes_captured_legacy_predecessor(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, "jules-predecessor", "jules", "")
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(
        authority,
        "codex-cloud",
        "codex-alias",
        accepted_retry_authority(
            authority,
            monkeypatch,
            {
                "base_branch": "original-base",
                "publication_head_repository": "owner/repo",
                "publication_head_ref": "issue-2223-attempt-5-codex-cloud",
            },
        ),
        predecessor=("jules", "jules-predecessor", ""),
    )
    store.allocate_numeric_attempt(authority.request_id, [4])
    store.record_outcome(
        authority.request_id,
        "accepted",
        external_id="task-daemon-repaired",
        external_url="https://example.test/tasks/task-daemon-repaired",
        environment_id="original-environment",
    )
    slots = ImplementationSlotRepository("owner/repo", 2)
    assert slots.reserve(ImplementationOwner("issue", 2223))
    engine = AutomationEngine(MagicMock(), config=AutomationConfig())
    engine.implementation_slots = slots

    outcome, reason = _reconciler(engine).reconcile(authority.request_id)

    assert outcome is ExplicitTargetOutcome.SUCCESS
    assert "phase=accepted-current" in reason
    assert manager.read_bindings_strict()["2223"] == CloudTaskBinding("codex-cloud", "task-daemon-repaired", "codex-alias")
    run = CloudRunRepository("owner/repo").get(2223, 5)
    assert run is not None
    assert (
        run.task_id,
        run.environment_id,
        run.base_branch,
        run.task_url,
        run.launch_identity,
        run.publication_head_repository,
        run.publication_head_ref,
    ) == (
        "task-daemon-repaired",
        "original-environment",
        "original-base",
        "https://example.test/tasks/task-daemon-repaired",
        authority.request_id,
        "owner/repo",
        "issue-2223-attempt-5-codex-cloud",
    )


@pytest.mark.parametrize("retained_url", ["https://chatgpt.com/codex/tasks/task_e_Retained7", None])
def test_daemon_reconstructs_canonical_url_from_retained_task_identity(tmp_path, monkeypatch, retained_url):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(
        authority,
        "codex-cloud",
        "codex-alias",
        accepted_retry_authority(
            authority,
            monkeypatch,
            {
                "base_branch": "main",
                "publication_head_repository": "owner/repo",
                "publication_head_ref": "issue-2223-attempt-5-codex-cloud",
            },
        ),
    )
    store.allocate_numeric_attempt(authority.request_id, [4])
    store.record_outcome(
        authority.request_id,
        "accepted",
        external_id="task_e_Retained7",
        external_url=retained_url,
        environment_id="retained-environment",
    )
    slots = ImplementationSlotRepository("owner/repo", 2)
    assert slots.reserve(ImplementationOwner("issue", 2223))
    engine = AutomationEngine(MagicMock(), config=AutomationConfig())
    engine.implementation_slots = slots

    outcome, _ = _reconciler(engine).reconcile(authority.request_id)

    assert outcome is ExplicitTargetOutcome.SUCCESS
    run = CloudRunRepository("owner/repo").get(2223, 5)
    assert run is not None
    assert run.task_id == "task_e_Retained7"
    assert run.task_url == "https://chatgpt.com/remote/task_e_Retained7"


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_owned_retry_promotes_attributed_predecessor_and_replay_preserves_run(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, "jules-old", provider="jules", backend_name="jules")
    client = mock_client_type.return_value
    client.environment_id = "environment-original"
    client.submit_task.return_value = CodexSubmissionResult(
        CodexSubmissionOutcome.ACCEPTED,
        "task-new",
        "https://example.test/tasks/task-new",
    )

    first = _dispatch(_authority())
    run_repo = CloudRunRepository("owner/repo")
    run_repo.add_pull_request(2223, 5, 91)
    replay = _dispatch(_authority(), backend="codex-alias", branch="changed-after-acceptance")

    client.submit_task.assert_called_once()
    assert first == ["Started Codex Cloud task 'task-new' for issue #2223"]
    assert "already accepted" in replay[0]
    assert manager.read_bindings_strict()["2223"] == CloudTaskBinding("codex-cloud", "task-new", "codex-alias")
    handoff = RetryDispatchRepository("owner/repo").get("request-1")
    assert handoff is not None
    assert (handoff.predecessor_provider, handoff.predecessor_task_id) == ("jules", "jules-old")
    assert handoff.projection_disposition == "accepted-current"
    run = run_repo.get(2223, 5)
    assert run is not None
    assert (run.environment_id, run.base_branch, run.task_url, run.pull_request_numbers) == (
        "environment-original",
        "main",
        "https://example.test/tasks/task-new",
        [91],
    )


def test_older_accepted_retry_is_retained_as_historical_when_later_receipt_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    manager = CloudManager("owner/repo")
    old = CloudTaskBinding("jules", "jules-old", "jules")
    assert manager.add_session(2223, old.task_id, provider=old.provider, backend_name=old.backend_name)
    store = RetryDispatchRepository("owner/repo")
    for authority, task in ((_authority("request-1", "logical-1"), "task-1"), (_authority("request-2", "logical-2"), "task-2")):
        store.claim(authority, "codex-cloud", "codex", {"base_branch": "main"}, predecessor=(old.provider, old.task_id, old.backend_name))
        store.record_outcome(authority.request_id, "accepted", external_id=task)

    disposition = manager.promote_retry_binding(
        2223,
        CloudTaskBinding("codex-cloud", "task-1", "codex"),
        old,
        lambda: store.is_latest_accepted("request-1"),
    )
    store.mark_historical("request-1", "later receipt")

    assert disposition == "historical"
    assert manager.read_bindings_strict()["2223"] == old
    assert store.get("request-1").projection_disposition == "accepted-historical"


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_unrecognized_conflict_retains_accepted_receipt_as_incomplete(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    client = mock_client_type.return_value
    client.environment_id = "env"
    client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, "task-new")
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, "known-old", provider="jules", backend_name="jules")

    original_promote = CloudManager.promote_retry_binding

    def replace_before_promotion(self, issue_number, binding, predecessor, may_promote, *args):
        self.add_session(issue_number, "unknown-racer", provider="claude-routine", backend_name="claude")
        return original_promote(self, issue_number, binding, predecessor, may_promote, *args)

    with patch.object(CloudManager, "promote_retry_binding", replace_before_promotion):
        result = _dispatch(_authority())

    assert "tracking is incomplete" in result[0]
    handoff = RetryDispatchRepository("owner/repo").get("request-1")
    assert handoff is not None
    assert handoff.outcome == "accepted"
    assert handoff.external_id == "task-new"
    assert handoff.projection_disposition == "accepted-tracking-incomplete"
    assert manager.read_bindings_strict()["2223"].task_id == "unknown-racer"


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
@pytest.mark.usefixtures("admitted_specification_repository_pair")
def test_ordinary_retry_dispatch_prefers_exact_receipt_over_predecessor_pointer(mock_client_type, tmp_path, monkeypatch):
    """The logical retry result and replay retain T2 when CSV still names T1."""
    monkeypatch.setenv("HOME", str(tmp_path))
    alias = "codex-alias"
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, "task-predecessor", provider="codex-cloud", backend_name=alias)
    authority = _authority()
    llm_config = LLMBackendConfiguration.load_from_dict({"backends": {alias: {"backend_type": "codex-cloud", "model": "gpt-test"}, "local-fallback": {"backend_type": "codex", "model": "local"}}})
    client = mock_client_type.return_value
    client.environment_id = "environment-new"
    client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, "task-retry-new")

    with (
        patch("auto_coder.llm_backend_config.get_llm_config", return_value=llm_config),
        patch("auto_coder.codex_cloud_client.get_llm_config", return_value=llm_config),
        patch("auto_coder.issue_processor.get_current_attempt", return_value=4),
        patch("auto_coder.issue_processor.increment_attempt", return_value=5),
        patch("auto_coder.issue_processor.get_commit_log", return_value=""),
        patch.object(CloudManager, "_write_bindings", side_effect=OSError("projection unavailable")),
        patch("auto_coder.cli_helpers.build_backend_manager") as fallback,
    ):
        first = invoke_adopted(
            _dispatch_issue_candidates,
            "owner/repo",
            {"number": 2223, "title": "Retry safely", "body": "", "labels": [], "specification_repository": "owner/spec", "specification_branch": "planning"},
            AutomationConfig(),
            MagicMock(),
            [alias, "local-fallback"],
            retry_authority=authority,
        )
        replay = invoke_adopted(
            _dispatch_issue_candidates,
            "owner/repo",
            {"number": 2223, "title": "Retry safely", "body": "", "labels": [], "specification_repository": "owner/spec", "specification_branch": "planning"},
            AutomationConfig(),
            MagicMock(),
            [alias, "local-fallback"],
            retry_authority=authority,
        )

    handoff = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert handoff is not None, (first.result, replay.result)
    assert (handoff.attempt_id, handoff.numeric_attempt, handoff.external_id) == (authority.attempt_id, 5, "task-retry-new")
    assert handoff.tracking_complete is False
    assert first.result.identity.implementation_attempt_id == authority.attempt_id
    assert first.result.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert first.result.provider_reference == "task-retry-new"
    assert first.result.tracking_complete is False
    assert replay.result.provider_reference == first.result.provider_reference
    assert replay.result.claim_incarnation == first.result.claim_incarnation
    assert replay.result.tracking_complete is False
    assert manager.get_binding(2223) == CloudTaskBinding("codex-cloud", "task-predecessor", alias)
    assert client.submit_task.call_count == 1
    fallback.assert_not_called()


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_absent_run_without_retained_environment_stays_incomplete(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    manager = CloudManager("owner/repo")
    predecessor = CloudTaskBinding("jules", "jules-old", "jules")
    assert manager.add_session(
        2223,
        predecessor.task_id,
        provider=predecessor.provider,
        backend_name=predecessor.backend_name,
    )
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(
        authority,
        "codex-cloud",
        "codex-alias",
        accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}),
        predecessor=(predecessor.provider, predecessor.task_id, predecessor.backend_name),
    )
    store.allocate_numeric_attempt(authority.request_id, [4])
    store.record_outcome(
        authority.request_id,
        "accepted",
        external_id="task-retained",
        external_url="https://example.test/tasks/task-retained",
    )

    result = _dispatch(authority)

    mock_client_type.assert_not_called()
    assert result == ["Accepted Codex Cloud task 'task-retained' for issue #2223, but tracking is incomplete: " "Accepted cloud run provenance is incomplete"]
    assert CloudRunRepository("owner/repo").get(2223, 5) is None
    assert manager.read_bindings_strict()["2223"] == predecessor
    retained = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert retained is not None
    assert retained.external_id == "task-retained"
    assert retained.projection_disposition == "accepted-tracking-incomplete"


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_claimed_retry_recovers_receipt_from_matching_accepted_run(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    client = mock_client_type.return_value
    client.environment_id = "environment-retained"
    client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, "task-recovered")
    authority = _authority()
    original = RetryDispatchRepository.record_outcome
    failed = False

    def fail_first_receipt(self, request_id, outcome, **kwargs):
        nonlocal failed
        if outcome == "accepted" and not failed:
            failed = True
            raise OSError("receipt journal unavailable")
        return original(self, request_id, outcome, **kwargs)

    with patch.object(RetryDispatchRepository, "record_outcome", fail_first_receipt):
        first = _dispatch(authority)
    replay = _dispatch(authority)

    assert "receipt could not be persisted" in first[0]
    assert "already accepted" in replay[0]
    client.submit_task.assert_called_once()
    retained = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert retained is not None
    assert (retained.outcome, retained.external_id, retained.projection_disposition) == (
        "accepted",
        "task-recovered",
        "accepted-current",
    )


@pytest.mark.parametrize("retained_url", ["https://chatgpt.com/codex/tasks/task_e_Recovered8", ""])
@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_claimed_retry_canonicalizes_retained_run_url_without_resubmission(mock_client_type, retained_url, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(
        authority,
        "codex-cloud",
        "codex-alias",
        accepted_retry_authority(
            authority,
            monkeypatch,
            {
                "base_branch": "main",
                "publication_head_repository": "owner/repo",
                "publication_head_ref": "issue-2223-attempt-5-codex-cloud",
            },
        ),
    )
    store.allocate_numeric_attempt(authority.request_id, [4])
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            authority,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                task_id="task_e_Recovered8",
                backend_name="codex-alias",
                environment_id="retained-environment",
                base_branch="main",
                submission_outcome="accepted",
                task_url=retained_url,
                launch_identity=authority.request_id,
                publication_head_repository="owner/repo",
                publication_head_ref="issue-2223-attempt-5-codex-cloud",
            ),
        )
    )

    result = _dispatch(authority)

    mock_client_type.return_value.submit_task.assert_not_called()
    assert "already accepted" in result[0]
    canonical = "https://chatgpt.com/remote/task_e_Recovered8"
    handoff = RetryDispatchRepository("owner/repo").get(authority.request_id)
    run = CloudRunRepository("owner/repo").get(2223, 5)
    assert handoff is not None and handoff.external_url == canonical
    assert run is not None and run.task_url == canonical


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_run_write_failure_retains_receipt_and_repairs_without_resubmission(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    client = mock_client_type.return_value
    client.environment_id = "environment-retained"
    client.submit_task.return_value = CodexSubmissionResult(
        CodexSubmissionOutcome.ACCEPTED,
        "task-after-run-failure",
        "https://example.test/task-after-run-failure",
    )
    original = CloudRunRepository.update_claim
    failed = False

    def fail_once(self, run):
        nonlocal failed
        if run.submission_outcome == "accepted" and not failed:
            failed = True
            raise OSError("run store unavailable")
        return original(self, run)

    with patch.object(CloudRunRepository, "update_claim", fail_once):
        first = _dispatch(authority)
    replay = _dispatch(authority)

    assert "tracking is incomplete" in first[0]
    assert "already accepted" in replay[0]
    client.submit_task.assert_called_once()
    run = CloudRunRepository("owner/repo").get(2223, 5)
    assert run is not None
    assert (run.task_id, run.environment_id, run.submission_outcome) == (
        "task-after-run-failure",
        "environment-retained",
        "accepted",
    )
    handoff = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert handoff is not None
    assert (handoff.external_id, handoff.environment_id, handoff.projection_disposition) == (
        "task-after-run-failure",
        "environment-retained",
        "accepted-current",
    )


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_reconciler_repairs_indeterminate_run_claim_without_resubmission(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    store = RetryDispatchRepository("owner/repo")
    store.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    store.allocate_numeric_attempt(authority.request_id, [4])
    store.record_outcome(
        authority.request_id,
        "accepted",
        external_id="task-after-run-failure",
        environment_id="environment-retained",
    )
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            authority,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                backend_name="codex-alias",
                environment_id="environment-retained",
                base_branch="main",
                submission_outcome="indeterminate",
                launch_identity=authority.request_id,
            ),
        )
    )
    engine = AutomationEngine(retry_controller_github(), config=AutomationConfig())

    outcome, _ = engine._codex_retry_reconciler("owner/repo").reconcile(authority.request_id)

    assert outcome is ExplicitTargetOutcome.SUCCESS
    mock_client_type.return_value.submit_task.assert_not_called()
    run = CloudRunRepository("owner/repo").get(2223, 5)
    assert run is not None
    assert (run.task_id, run.submission_outcome, run.launch_identity) == (
        "task-after-run-failure",
        "accepted",
        authority.request_id,
    )


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_missing_receipt_rejects_accepted_run_from_another_request(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    run = CloudRun(
        "owner/repo",
        2223,
        5,
        "codex-cloud",
        task_id="task-earlier",
        backend_name="codex-alias",
        environment_id="environment-earlier",
        base_branch="main",
        submission_outcome="accepted",
        launch_identity="different-request",
    )
    CloudRunRepository("owner/repo").save(run)
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, run.task_id, run.provider, run.backend_name)
    engine = AutomationEngine(MagicMock(), config=AutomationConfig())

    outcome, _ = engine._codex_retry_reconciler("owner/repo").reconcile(authority.request_id)

    assert outcome is ExplicitTargetOutcome.DEFERRED
    mock_client_type.return_value.submit_task.assert_not_called()
    assert RetryDispatchRepository("owner/repo").get(authority.request_id) is None
    assert CloudRunRepository("owner/repo").get(2223, 5) == run
    assert manager.read_bindings_strict()["2223"].task_id == "task-earlier"


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_legacy_accepted_retry_confirms_matching_current_projection(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    routing_path = Path.home() / ".auto-coder" / "issue-stage-routing.sqlite3"
    with sqlite3.connect(routing_path) as connection:
        connection.execute(
            "UPDATE implementation_retry_requests SET predecessor_captured=0,predecessor_provider=NULL,predecessor_task_id=NULL,predecessor_backend_name=NULL WHERE request_id=?",
            (authority.request_id,),
        )
    authority = IssueStageRoutingStore(routing_path).retry_request(authority.request_id)
    assert authority is not None
    dispatch = RetryDispatchRepository("owner/repo")
    dispatch.claim(authority, "codex-cloud", "codex-alias", accepted_retry_authority(authority, monkeypatch, {"base_branch": "main"}))
    handoff = dispatch.allocate_numeric_attempt(authority.request_id, [4])
    assert handoff.numeric_attempt == 5
    dispatch.record_outcome(
        authority.request_id,
        "accepted",
        external_id="legacy-task",
        external_url="https://example.test/legacy-task",
    )
    CloudRunRepository("owner/repo").save(
        accepted_retry_run(
            authority,
            monkeypatch,
            CloudRun(
                "owner/repo",
                2223,
                5,
                "codex-cloud",
                task_id="legacy-task",
                backend_name="codex-alias",
                environment_id="legacy-environment",
                base_branch="main",
                task_url="https://example.test/legacy-task",
            ),
        )
    )
    assert CloudManager("owner/repo").add_session(2223, "legacy-task", "codex-cloud", "codex-alias")

    result = _dispatch(authority)

    mock_client_type.assert_not_called()
    assert "already accepted" in result[0]
    retained = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert retained is not None
    assert retained.projection_disposition == "accepted-current"


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_unreadable_or_mismatched_durable_authority_prevents_creation(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = _authority()
    with patch.object(IssueStageRoutingStore, "retry_request", side_effect=OSError("authority store unreadable")):
        unreadable = _dispatch(authority)

    with (
        patch("auto_coder.issue_processor.get_current_attempt", return_value=4),
        patch("auto_coder.issue_processor.get_commit_log", return_value=""),
    ):
        mismatched = invoke_adopted(
            _process_issue_codex_cloud_mode,
            "owner/repo",
            {"number": 2224, "title": "Wrong target", "body": "", "labels": []},
            AutomationConfig(),
            MagicMock(),
            "codex-alias",
            retry_authority=authority,
        )

    mock_client_type.assert_not_called()
    assert "authority store unreadable" in unreadable[0]
    assert "does not match owned dispatch authority" in mismatched[0]


@patch("auto_coder.codex_cloud_client.CodexCloudClient")
def test_binding_installed_after_admission_is_not_treated_as_predecessor(mock_client_type, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    manager = CloudManager("owner/repo")
    assert manager.add_session(2223, "predecessor", provider="jules", backend_name="jules")
    authority = _authority()
    assert manager.add_session(2223, "unrelated", provider="claude-routine", backend_name="claude")
    client = mock_client_type.return_value
    client.environment_id = "environment"
    client.submit_task.return_value = CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, "task-new")

    result = _dispatch(authority)

    assert "tracking is incomplete" in result[0]
    assert manager.read_bindings_strict()["2223"].task_id == "unrelated"
    retained = RetryDispatchRepository("owner/repo").get(authority.request_id)
    assert retained is not None
    assert retained.projection_disposition == "accepted-tracking-incomplete"


def test_acceptance_and_cross_provider_promotion_share_one_stale_writer_fence(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    manager = CloudManager("owner/repo")
    predecessor = CloudTaskBinding("jules", "predecessor", "jules")
    assert manager.add_session(2223, predecessor.task_id, predecessor.provider, predecessor.backend_name)
    first = _authority("request-1")
    second = _authority("request-2")
    store = RetryDispatchRepository("owner/repo")
    for authority, route in (
        (first, "claude-routine"),
        (second, "codex-cloud"),
    ):
        store.claim(
            authority,
            route,
            route,
            {"base_branch": "main"},
            predecessor=(predecessor.provider, predecessor.task_id, predecessor.backend_name),
        )
    store.record_outcome(first.request_id, "accepted", external_id="claude-task")

    reached_check = Event()
    release_check = Event()

    def older_promotion() -> str:
        def checked() -> bool:
            reached_check.set()
            release_check.wait(timeout=5)
            return store.is_latest_accepted(first.request_id)

        return manager.promote_retry_binding(
            2223,
            CloudTaskBinding("claude-routine", "claude-task", "claude-routine"),
            predecessor,
            checked,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        older = pool.submit(older_promotion)
        assert reached_check.wait(timeout=5)

        def accept_and_promote_newer() -> str:
            store.record_outcome(second.request_id, "accepted", external_id="codex-task")
            disposition = manager.promote_retry_binding(
                2223,
                CloudTaskBinding("codex-cloud", "codex-task", "codex-cloud"),
                predecessor,
                lambda: store.is_latest_accepted(second.request_id),
                (CloudTaskBinding("claude-routine", "claude-task", "claude-routine"),),
            )
            store.mark_prior_accepted_historical(second.request_id)
            return disposition

        newer = pool.submit(accept_and_promote_newer)
        release_check.set()
        assert older.result(timeout=5) == "current"
        assert newer.result(timeout=5) == "current"

    assert manager.read_bindings_strict()["2223"].task_id == "codex-task"
    assert store.get(first.request_id).projection_disposition == "accepted-historical"

    assert (
        _acknowledge_retry_projection(
            manager,
            store,
            first.request_id,
            2223,
            CloudTaskBinding("claude-routine", "claude-task", "claude-routine"),
        )
        == "historical"
    )
    assert store.get(first.request_id).projection_disposition == "accepted-historical"


import sqlite3
