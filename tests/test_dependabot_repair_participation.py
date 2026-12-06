import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, ProcessedPRResult, PRProcessingOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.local_job_handoff import (
    DependabotRepairParticipation,
    InvocationOutcome,
    LocalJobKind,
    LocalJobState,
    LocalJobStore,
    LocalJobStoreUnavailable,
)
from auto_coder.local_job_runner import LocalJobExecutionResult, LocalJobRunner
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters
from auto_coder.pr_processor import (
    _offer_selected_local_pr_repair,
    evaluate_dependency_bot_admission,
    local_pr_repair_context,
)
from auto_coder.pr_repair_dispatch import RepairDisposition, RepairKind
from auto_coder.pr_repair_workspace import PRRepairWorkspaceProducer
from tests.ci_observation_fakes import authoritative_ci_status
from tests.pr_automation_fakes import install_pr_history
from tests.test_local_pr_repair_engine_entry import _dependabot_pr
from tests.test_pr_repair_finalizer import observer
from tests.test_z_local_ci_repair_job import Harness, git, snapshot, wait_until


def _participation(head: str) -> DependabotRepairParticipation:
    return DependabotRepairParticipation(
        repository="owner/repo",
        pr_number=42,
        head_repository="owner/repo",
        head_ref="dependabot/pip/example-2",
        admitted_head_sha=head,
        base_repository="owner/repo",
        base_ref="main",
        admitted_base_identity="base-sha",
        source_evidence_identity="check:1:99",
    )


def test_participation_is_durable_idempotent_and_preserves_first_provenance(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    store = LocalJobStore(path)

    first = store.record_dependabot_repair_participation(_participation("first-head"))
    duplicate = store.record_dependabot_repair_participation(_participation("newer-head"))

    assert first.admitted_head_sha == "first-head"
    assert duplicate == first
    assert LocalJobStore(path).get_dependabot_repair_participation_strict("owner/repo", 42) == first
    assert store.get_dependabot_repair_participation_strict("owner/repo", 99) is None


def test_competing_writers_create_one_participation_identity(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    LocalJobStore(path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        records = tuple(
            pool.map(
                lambda head: LocalJobStore(path).record_dependabot_repair_participation(_participation(head)),
                ("head-a", "head-b"),
            )
        )

    assert records[0] == records[1]
    assert records[0].admitted_head_sha in {"head-a", "head-b"}


def test_malformed_persisted_participation_is_unavailable_not_absent(tmp_path):
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    with store._connect() as connection:
        connection.execute(
            "INSERT INTO dependabot_repair_participation VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("owner/repo", 42, "", "branch", "head", "owner/repo", "main", "base", "evidence", 1.0),
        )

    with pytest.raises(LocalJobStoreUnavailable, match="unavailable"):
        store.get_dependabot_repair_participation_strict("owner/repo", 42)


def test_production_runtime_routes_participating_bot_to_ci_and_conflict_adapters(tmp_path):
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    store.record_dependabot_repair_participation(_participation("head"))
    metadata = {
        "number": 42,
        "user": {"login": "dependabot[bot]"},
        "head": {"ref": "dependabot/pip/example-2", "sha": "head"},
        "base": {"ref": "main", "sha": "base-sha"},
    }
    github = Mock()
    config = SimpleNamespace(CI_CANCELLATION_RECOVERY=(), ENABLE_MERGEABILITY_REMEDIATION=True)
    job = SimpleNamespace(repository="owner/repo", target_number=42, invocation_input="{}")

    with patch("auto_coder.pr_local_job_runtime.assess_pr_automation", return_value=SimpleNamespace(allowed=True)):
        adapters = build_pr_local_job_adapters(github, config, store, repository_path=tmp_path)
        assert adapters[LocalJobKind.PR_CI_FAILURE]._ports.local_route(job, metadata) is True
        assert adapters[LocalJobKind.PR_MERGE_CONFLICT]._route_authority(job, metadata) is True


def test_participating_dependabot_runs_production_patch_repair_pipeline(tmp_path: Path, _use_real_commands) -> None:
    """The supported handler, runtime adapter, workspace and result stay joined."""
    harness = Harness.create(tmp_path)
    pr = harness.github.get_pull_request_metadata_strict("owner/repo", 17)
    pr["body"] = ""
    pr["mergeable"] = True
    pr["user"] = {"login": "dependabot[bot]"}
    harness.github.get_pull_request_metadata_strict.side_effect = lambda *_args: pr
    authority = CIRepairAuthority(True, "current exact-head CI failure", harness.head, snapshot(harness.head))
    ci_read = authoritative_ci_status(success=False, ids=[1])
    with (
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=ci_read),
        patch("auto_coder.ci_repair_authority.current_ci_failure_authority", return_value=nullcontext(authority)),
    ):
        admission = evaluate_dependency_bot_admission(harness.github, "owner/repo", pr, AutomationConfig(), harness.store)

    assert admission.allowed is True
    participation = harness.store.get_dependabot_repair_participation_strict("owner/repo", 17)
    assert participation is not None
    assert participation.source_evidence_identity == "workflow:101:run:202:attempt:1"
    job_id = harness.offer_from_pr_handler(participating_dependabot=True)

    with (
        patch("auto_coder.ci_repair_authority.current_ci_failure_authority", harness.authority),
        patch("auto_coder.pr_processor.build_durable_ci_correction", side_effect=lambda job, prepared, *_args: harness.correction(job, prepared)),
    ):
        adapters = build_pr_local_job_adapters(harness.github, AutomationConfig(), harness.store, repository_path=harness.controller)
        runner = LocalJobRunner(harness.store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters=adapters)
        assert runner.poll() == 1
        wait_until(lambda: runner.active_count() == 0)

    completed = harness.store.get(job_id)
    assert completed is not None and completed.provider_entered
    assert completed.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    assert completed.invocation_outcome is InvocationOutcome.COMPLETED
    artifact = harness.store.get_result_artifact(completed.result_reference)
    assert artifact is not None
    verified = PRRepairWorkspaceProducer(harness.store, harness.root / "workspaces").revalidate_result(completed, artifact)
    assert dict(verified.manifest.changed_files)["feature.txt"] is not None
    assert Path(verified.manifest.workspace, "feature.txt").read_text(encoding="utf-8") == "repaired\n"
    git(Path(verified.manifest.workspace), "config", "user.email", "test@example.com")
    git(Path(verified.manifest.workspace), "config", "user.name", "Test")
    assert harness.editor_calls == 1
    runner.close()

    # Stop at the durable publication receipt, before settlement, then reopen
    # the same job and verify that recovery neither invokes nor publishes again.
    from auto_coder.git_commit import git_push as real_push
    from auto_coder.pr_repair_finalizer import PRRepairJobFinalizer, PRRepairPublicationDisposition

    with (
        patch("auto_coder.pr_repair_finalizer.git_push", wraps=real_push) as push,
        patch.object(harness.store, "settle", return_value=False),
    ):
        interrupted = PRRepairJobFinalizer(harness.store, observer(harness.remote, harness.base), lambda *_: True).finalize(job_id)
        published = git(harness.remote, "rev-parse", "refs/heads/feature")
        receipt = harness.store.get_effect_strict(job_id, completed.execution_incarnation, "push")
        assert interrupted.disposition is PRRepairPublicationDisposition.PENDING
        assert receipt is not None and receipt.state == "completed" and published in receipt.evidence, interrupted
        assert published != harness.head
        assert harness.store.get(job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING

        reopened = LocalJobStore(harness.store.path)
        recovery_runner = LocalJobRunner(reopened, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters=adapters)
        recovery_runner.recover_unsettled()
        recovery_runner.close()
        recovered = PRRepairJobFinalizer(reopened, observer(harness.remote, harness.base), lambda *_: True).finalize(job_id)
        assert recovered.disposition is PRRepairPublicationDisposition.PUBLISHED
        assert reopened.get(job_id).state is LocalJobState.SETTLED
        assert git(harness.remote, "rev-parse", "refs/heads/feature") == published
        assert push.call_count == 1
        assert harness.editor_calls == 1


def _participating_production_scope(engine: AutomationEngine, pr: dict) -> ExitStack:
    """Control external boundaries without replacing dependency admission."""
    stack = ExitStack()
    engine.refresh_review_adjudications = MagicMock()
    engine._is_pr_author_allowed = MagicMock(return_value=True)
    unsafe = stack.enter_context(patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr"))
    unsafe.return_value = MagicMock(closed=False, metadata_error=None, actions=[], authoritative_pr_data=pr)
    stack.enter_context(patch("auto_coder.pr_processor._close_empty_pr", return_value=MagicMock(closed=False, actions=[], issue_numbers=[])))
    label = stack.enter_context(patch("auto_coder.automation_engine.LabelManager"))
    label.return_value.__enter__.return_value = True
    stack.enter_context(patch("auto_coder.pr_processor._selected_local_backend_name", return_value="codex"))
    stack.enter_context(patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None))
    return stack


def test_dependabot_participation_survives_capacity_wait_and_restart_before_job_offer(tmp_path: Path) -> None:
    """A pre-reservation interruption retains adoption without inventing a job."""
    jobs_path = tmp_path / "jobs.sqlite3"
    slots_path = tmp_path / "slots.json"
    github = MagicMock()
    pr = _dependabot_pr(23)
    github.get_authenticated_controller_identity.return_value = None
    github.get_pull_request_metadata_strict.return_value = pr
    github.get_pr_details.side_effect = lambda metadata: metadata
    install_pr_history(github, lambda _repo, _number: pr["head"]["sha"])
    config = AutomationConfig()

    def build_engine() -> AutomationEngine:
        engine = AutomationEngine(github, config)
        engine.local_job_store = LocalJobStore(jobs_path)
        engine.implementation_slots = ImplementationSlotRepository("owner/repo", 1, slots_path)
        engine.implementation_slots.resolve_owner = MagicMock(return_value=ImplementationOwner("pr", 23))  # type: ignore[method-assign]
        engine.refresh_review_adjudications = MagicMock()
        engine._is_pr_author_allowed = MagicMock(return_value=True)
        return engine

    first = build_engine()
    occupying = ImplementationOwner("issue", 99)
    assert first.implementation_slots.reserve_new(occupying)
    ci_read = authoritative_ci_status(success=False, ids=[23])
    observed = ci_read("owner/repo", pr).observation
    assert observed is not None
    authority = CIRepairAuthority(True, "terminal failure", pr["head"]["sha"], observed)

    with (
        patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr", return_value=MagicMock(closed=False, metadata_error=None, actions=[], authoritative_pr_data=pr)),
        patch("auto_coder.pr_processor._close_empty_pr", return_value=MagicMock(closed=False, actions=[], issue_numbers=[])),
        patch("auto_coder.automation_engine.LabelManager") as label,
        patch("auto_coder.pr_processor._check_github_actions_status", side_effect=ci_read),
        patch("auto_coder.ci_repair_authority.current_ci_failure_authority") as authority_read,
        patch("auto_coder.automation_engine.process_pull_request") as process,
    ):
        authority_read.return_value.__enter__.return_value = authority
        label.return_value.__enter__.return_value = True
        deferred = first._process_single_candidate_unified("owner/repo", Candidate("pr", pr, 1), config, origin="worker")

    assert deferred.capacity_deferred is True
    process.assert_not_called()
    participation = LocalJobStore(jobs_path).get_dependabot_repair_participation_strict("owner/repo", 23)
    assert participation is not None and participation.source_evidence_identity == "check:1:23"
    assert LocalJobStore(jobs_path).discover_unsettled() == ()
    assert first.implementation_slots.active_execution_ids(ImplementationOwner("pr", 23)) == ()

    # Reconstruct the controller from disk, release ordinary capacity, and
    # re-enter through the same production origin.  The retained record must
    # select ordinary ownership and offer exactly one durable job without a
    # second external event or a synthetic local-origin marker.
    restarted = build_engine()
    contender = build_engine()
    restarted.implementation_slots.release(occupying)
    entered = Event()
    release = Event()

    def contested_process(_github, _config, repository, data, **kwargs):  # type: ignore[no-untyped-def]
        entered.set()
        assert release.wait(5)
        with local_pr_repair_context(kwargs["local_repair_context"]):
            repair = _offer_selected_local_pr_repair(repository, data, RepairKind.CI_FAILURE, github, ci_authority=authority)
        assert repair is not None
        return ProcessedPRResult(data, [repair.reason], outcome=PRProcessingOutcome.DEFERRED, repair_result=repair)

    with _participating_production_scope(restarted, pr), patch("auto_coder.automation_engine.process_pull_request", side_effect=contested_process):
        with ThreadPoolExecutor(max_workers=2) as pool:
            winner = pool.submit(restarted._process_single_candidate_unified, "owner/repo", Candidate("pr", pr, 1), config, origin="capacity-release")
            assert entered.wait(2)
            loser = pool.submit(contender._process_single_candidate_unified, "owner/repo", Candidate("pr", pr, 1), config, origin="competing-worker")
            # The first worker is held after reservation and before offer.  A
            # contender must remain serialized at this material checkpoint;
            # it cannot manufacture a second execution or job.
            assert not loser.done()
            assert len(restarted.implementation_slots.active_execution_ids(ImplementationOwner("pr", 23))) == 1
            assert LocalJobStore(jobs_path).discover_unsettled() == ()
            release.set()
            resumed = winner.result(timeout=5)
            contested = loser.result(timeout=5)

    assert resumed.repair_result is not None and resumed.repair_result.local_handoff is not None
    assert contested.repair_result is None or contested.repair_result.disposition is RepairDisposition.DEFERRED
    jobs = LocalJobStore(jobs_path).discover_unsettled()
    assert len(jobs) == 1
    assert jobs[0].target_number == 23
    assert jobs[0].implementation_execution_id == resumed.repair_result.local_handoff.implementation_execution_id

    # A second reconstruction must attach to that exact retained job instead
    # of re-offering the repair.  Drive the normal runner boundary through a
    # provider result and settlement to prove the participation-to-finalizer
    # lifecycle, not merely persistence plus a successful offer.
    recovered = build_engine()
    recovered._check_and_handle_closed_branch = MagicMock(return_value=True)
    recovered._create_candidate_from_single = MagicMock(return_value=Candidate("pr", pr, 1))
    invoked: list[str] = []

    class Adapter:
        def authorize_provider_entry(self, job):  # type: ignore[no-untyped-def]
            assert LocalJobStore(jobs_path).get_dependabot_repair_participation_strict("owner/repo", 23) is not None
            assert recovered.implementation_slots.active_execution_ids(ImplementationOwner("pr", 23)) == (job.implementation_execution_id,)
            return True

        def invoke(self, job):  # type: ignore[no-untyped-def]
            invoked.append(job.job_id)
            return LocalJobExecutionResult(InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")

    with (
        _participating_production_scope(recovered, pr),
        patch("auto_coder.automation_engine.process_pull_request", side_effect=AssertionError("retained job must not be offered again")) as process,
        patch("auto_coder.pr_local_job_runtime.build_pr_local_job_adapters", return_value={LocalJobKind.PR_CI_FAILURE: Adapter()}),
    ):
        completed = recovered.process_single("owner/repo", "pr", 23, explicit_only=True)

    process.assert_not_called()
    assert completed["errors"] == []
    assert invoked == [jobs[0].job_id]
    settled = LocalJobStore(jobs_path).get(jobs[0].job_id)
    assert settled is not None and settled.state is LocalJobState.SETTLED
    assert settled.invocation_outcome is InvocationOutcome.CANNOT_FIX
    assert recovered.implementation_slots.active_execution_ids(ImplementationOwner("pr", 23)) == ()


def test_capacity_release_wakes_participating_dependabot_without_new_invalidation(tmp_path: Path, monkeypatch) -> None:
    """The durable invalidation worker resumes retained participation itself."""
    jobs_path = tmp_path / "jobs.sqlite3"
    slots_path = tmp_path / "slots.json"
    invalidations_path = tmp_path / "invalidations.sqlite3"
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(invalidations_path))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    github = MagicMock()
    pr = _dependabot_pr(31)
    github.get_authenticated_controller_identity.return_value = None
    github.get_pull_request_metadata_strict.return_value = pr
    github.get_pr_details.side_effect = lambda metadata: metadata
    install_pr_history(github, lambda _repo, _number: pr["head"]["sha"])
    config = AutomationConfig()
    ci_read = authoritative_ci_status(success=False, ids=[31])
    observed = ci_read("owner/repo", pr).observation
    assert observed is not None
    authority = CIRepairAuthority(True, "terminal failure", pr["head"]["sha"], observed)

    def build_engine() -> AutomationEngine:
        engine = AutomationEngine(github, config)
        engine.local_job_store = LocalJobStore(jobs_path)
        engine.implementation_slots = ImplementationSlotRepository("owner/repo", 1, slots_path)
        engine.refresh_review_adjudications = MagicMock()
        engine._is_pr_author_allowed = MagicMock(return_value=True)
        return engine

    async def wait_for(predicate, message: str) -> None:  # type: ignore[no-untyped-def]
        for _ in range(400):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(message)

    first = build_engine()
    occupying = ImplementationOwner("issue", 88)
    assert first.implementation_slots.reserve_new(occupying)

    async def retain_while_full() -> None:
        with (
            _participating_production_scope(first, pr),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=ci_read),
            patch("auto_coder.ci_repair_authority.current_ci_failure_authority", return_value=nullcontext(authority)),
            patch("auto_coder.automation_engine.process_pull_request", side_effect=AssertionError("full capacity must defer before processing")),
        ):
            await first.invalidate_entity("owner/repo", "pr", 31)
            worker = asyncio.create_task(first._worker_loop("owner/repo", 0))
            try:
                await wait_for(
                    lambda: first.invalidations._connection.execute(
                        "SELECT capacity_waiting FROM entity_invalidations WHERE repository = ? AND entity_number = ?",
                        ("owner/repo", 31),
                    ).fetchone()
                    == (1,),
                    "worker did not retain the capacity wait",
                )
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(retain_while_full())
    participation = LocalJobStore(jobs_path).get_dependabot_repair_participation_strict("owner/repo", 31)
    assert participation is not None
    assert LocalJobStore(jobs_path).discover_unsettled() == ()

    restarted = build_engine()
    restarted.implementation_slots.release(occupying)
    restarted._get_implementation_slots = MagicMock(return_value=restarted.implementation_slots)
    restarted._run_due_reclamation_checks = AsyncMock(return_value=0)
    restarted._refill_normal_implementation_slots = AsyncMock(return_value=True)

    def offer_repair(_github, _config, repository, data, **kwargs):  # type: ignore[no-untyped-def]
        with local_pr_repair_context(kwargs["local_repair_context"]):
            repair = _offer_selected_local_pr_repair(repository, data, RepairKind.CI_FAILURE, github, ci_authority=authority)
        assert repair is not None
        return ProcessedPRResult(data, [repair.reason], outcome=PRProcessingOutcome.DEFERRED, repair_result=repair)

    async def resume_from_retained_wait() -> None:
        with (
            _participating_production_scope(restarted, pr),
            patch("auto_coder.automation_engine.process_pull_request", side_effect=offer_repair),
            patch("auto_coder.automation_engine.CAPACITY_STATE_CHECK_INTERVAL_SECONDS", 0.01),
        ):
            invalidator = asyncio.create_task(restarted._invalidation_loop("owner/repo"))
            worker = asyncio.create_task(restarted._worker_loop("owner/repo", 0))
            await wait_for(lambda: restarted._invalidation_wake_event is not None, "invalidation consumer did not start")
            observer = asyncio.create_task(restarted._capacity_refill_loop("owner/repo"))
            try:
                await wait_for(lambda: len(LocalJobStore(jobs_path).discover_unsettled()) == 1, "retained target did not produce one job")
            finally:
                observer.cancel()
                invalidator.cancel()
                worker.cancel()
                await asyncio.gather(observer, invalidator, worker, return_exceptions=True)
            assert await restarted._wake_pr_capacity_waiters("owner/repo") == 0

    asyncio.run(resume_from_retained_wait())
    jobs = LocalJobStore(jobs_path).discover_unsettled()
    assert len(jobs) == 1
    assert jobs[0].target_number == 31
