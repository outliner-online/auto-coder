"""Production-entry regressions for durable local PR repair handoff (#2560)."""

from __future__ import annotations

import asyncio
import threading
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, ProcessedPRResult, PRProcessingOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobState, LocalJobStore
from auto_coder.local_job_runner import LocalJobExecutionResult, LocalJobRunner
from auto_coder.pr_processor import DependencyBotAdmissionDecision, _offer_selected_local_pr_repair, local_pr_repair_context
from auto_coder.pr_repair_dispatch import RepairDisposition, RepairKind
from tests.ci_observation_fakes import authoritative_ci_status
from tests.pr_automation_fakes import install_pr_history


def _pr(number: int) -> dict:
    return {
        "number": number,
        "title": f"repair {number}",
        "body": "<!-- auto-coder:local-llm -->",
        "state": "open",
        "merged": False,
        "labels": [],
        "user": {"login": "human"},
        "head": {"repo": {"full_name": "owner/repo"}, "ref": f"feature-{number}", "sha": f"H{number}"},
        "base": {"repo": {"full_name": "owner/repo"}, "ref": "main", "sha": "B1"},
    }


def _dependabot_pr(number: int) -> dict:
    pr = _pr(number)
    pr["body"] = ""
    pr["user"] = {"login": "dependabot[bot]"}
    pr["author"] = "dependabot[bot]"
    pr["head"]["ref"] = "dependabot/pip/example-2"
    pr["mergeable"] = True
    return pr


@pytest.mark.parametrize("auto_merge", [True, False])
@pytest.mark.parametrize("mergeable", [True, False])
def test_unified_entry_persists_dependabot_participation_before_owner_resolution(tmp_path: Path, auto_merge: bool, mergeable: bool) -> None:
    """The supported engine origin creates adoption before capacity/ownership."""
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    github = MagicMock()
    pr = _dependabot_pr(17)
    pr["mergeable"] = mergeable
    github.get_authenticated_controller_identity.return_value = None
    github.get_pull_request_metadata_strict.return_value = pr
    install_pr_history(github, lambda _repo, _number: pr["head"]["sha"])
    config = AutomationConfig()
    config.AUTO_MERGE_DEPENDABOT_PRS = auto_merge
    engine = AutomationEngine(github, config)
    engine.local_job_store = jobs
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")

    def resolve_owner(kind, data, client):  # type: ignore[no-untyped-def]
        assert jobs.get_dependabot_repair_participation_strict("owner/repo", 17) is not None
        return ImplementationOwner("pr", 17)

    engine.implementation_slots.resolve_owner = MagicMock(side_effect=resolve_owner)  # type: ignore[method-assign]
    stack = ExitStack()
    engine.refresh_review_adjudications = MagicMock()
    engine._is_pr_author_allowed = MagicMock(return_value=True)
    unsafe = stack.enter_context(patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr"))
    unsafe.return_value = MagicMock(closed=False, metadata_error=None, actions=[], authoritative_pr_data=pr)
    stack.enter_context(patch("auto_coder.pr_processor._close_empty_pr", return_value=MagicMock(closed=False, actions=[], issue_numbers=[])))
    label = stack.enter_context(patch("auto_coder.automation_engine.LabelManager"))
    label.return_value.__enter__.return_value = True
    stack.enter_context(patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=False, ids=[7])))
    authority = MagicMock(allowed=True, failure_identities=("check:7",), reason="terminal failure")
    authority.__enter__.return_value = authority
    authority.__exit__.return_value = False
    stack.enter_context(patch("auto_coder.ci_repair_authority.current_ci_failure_authority", return_value=authority))
    process = stack.enter_context(patch("auto_coder.automation_engine.process_pull_request"))
    process.return_value = ProcessedPRResult(pr, ["observed"], outcome=PRProcessingOutcome.DEFERRED)

    with stack:
        result = engine._process_single_candidate_unified("owner/repo", Candidate("pr", pr, 1), config, origin="worker")

    assert result.outcome is PRProcessingOutcome.DEFERRED
    record = LocalJobStore(tmp_path / "jobs.sqlite3").get_dependabot_repair_participation_strict("owner/repo", 17)
    assert record is not None and record.source_evidence_identity == "check:7"
    process.assert_called_once()


def test_dependabot_participation_survives_capacity_wait_and_restart_before_job_offer(tmp_path: Path) -> None:
    """A pre-reservation interruption retains adoption without inventing a job."""
    jobs_path = tmp_path / "jobs.sqlite3"
    slots_path = tmp_path / "slots.json"
    github = MagicMock()
    pr = _dependabot_pr(23)
    github.get_authenticated_controller_identity.return_value = None
    github.get_pull_request_metadata_strict.return_value = pr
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
    restarted.implementation_slots.release(occupying)
    with _production_scope(restarted), _install_real_offer(restarted, github, RepairKind.CI_FAILURE, ci_authority=authority):
        resumed = restarted._process_single_candidate_unified("owner/repo", Candidate("pr", pr, 1), config, origin="capacity-release")

    assert resumed.repair_result is not None and resumed.repair_result.local_handoff is not None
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
        _production_scope(recovered),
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


def _production_scope(engine: AutomationEngine):
    stack = ExitStack()
    engine.refresh_review_adjudications = MagicMock()
    engine._is_pr_author_allowed = MagicMock(return_value=True)
    stack.enter_context(patch("auto_coder.pr_processor.evaluate_dependency_bot_admission", return_value=DependencyBotAdmissionDecision(True)))
    unsafe = stack.enter_context(patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr"))
    unsafe.side_effect = lambda _client, _repo, candidate, _config, **_kwargs: MagicMock(closed=False, metadata_error=None, actions=[], authoritative_pr_data=candidate)
    stack.enter_context(patch("auto_coder.pr_processor._close_empty_pr", return_value=MagicMock(closed=False, actions=[], issue_numbers=[])))
    label = stack.enter_context(patch("auto_coder.automation_engine.LabelManager"))
    label.return_value.__enter__.return_value = True
    stack.enter_context(patch("auto_coder.pr_processor._selected_local_backend_name", return_value="codex"))
    stack.enter_context(patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None))
    return stack


def _install_real_offer(engine: AutomationEngine, github: MagicMock, kind: RepairKind = RepairKind.MERGE_CONFLICT, ci_authority=None):
    def process(_github, _config, repository, data, **_kwargs):
        with local_pr_repair_context(_kwargs["local_repair_context"]):
            repair = _offer_selected_local_pr_repair(repository, data, kind, github, conflict_eligible=True, ci_authority=ci_authority)
        assert repair is not None
        return ProcessedPRResult(data, [repair.reason], outcome=PRProcessingOutcome.DEFERRED, repair_result=repair)

    return patch("auto_coder.automation_engine.process_pull_request", side_effect=process)


def test_unified_pr_entry_retains_exact_execution_without_merge_or_slot_release(tmp_path: Path) -> None:
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    github = MagicMock()
    install_pr_history(github, lambda _repo, number: _pr(number)["head"]["sha"])
    github.get_pull_request_metadata_strict.side_effect = lambda _repo, number: _pr(number)
    engine = AutomationEngine(github, AutomationConfig())
    engine.local_job_store = jobs
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    engine.implementation_slots.resolve_owner = MagicMock(side_effect=lambda _kind, data, _github: ImplementationOwner("pr", data["number"]))  # type: ignore[method-assign]
    merge = MagicMock()

    with _production_scope(engine), _install_real_offer(engine, github), patch("auto_coder.pr_processor._merge_pr", merge):
        result = engine._process_single_candidate_unified("owner/repo", Candidate("pr", _pr(17), 0), engine.config, origin="worker")

    assert result.repair_result is not None and result.repair_result.disposition is RepairDisposition.DEFERRED
    handoff = result.repair_result.local_handoff
    assert handoff is not None
    retained = jobs.pr_repair_for_execution("owner/repo", 17, handoff.implementation_execution_id)
    assert retained is not None and retained.job_id == handoff.job_id
    assert engine.implementation_slots.active_execution_ids(ImplementationOwner("pr", 17)) == (handoff.implementation_execution_id,)
    merge.assert_not_called()


def test_linked_issue_owner_execution_is_transferred_to_pr_job(tmp_path: Path) -> None:
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    github = MagicMock()
    install_pr_history(github, lambda _repo, number: _pr(number)["head"]["sha"])
    linked_pr = _pr(17)
    linked_pr["body"] = "Closes #10\n<!-- auto-coder:local-llm -->"
    github.get_issue.return_value = {"number": 10, "state": "open"}
    github.get_pull_request_metadata_strict.return_value = linked_pr
    engine = AutomationEngine(github, AutomationConfig())
    engine.local_job_store = jobs
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")

    with _production_scope(engine), _install_real_offer(engine, github):
        result = engine._process_single_candidate_unified(
            "owner/repo",
            Candidate("pr", linked_pr, 0),
            engine.config,
            origin="worker",
        )

    assert result.repair_result is not None and result.repair_result.local_handoff is not None
    execution_id = result.repair_result.local_handoff.implementation_execution_id
    assert execution_id
    assert engine.implementation_slots.active_execution_ids(ImplementationOwner("issue", 10)) == (execution_id,)
    retained = jobs.pr_repair_for_execution("owner/repo", 17, execution_id)
    assert retained is not None and retained.job_id == result.repair_result.local_handoff.job_id


@pytest.mark.asyncio
async def test_pr_worker_processes_second_candidate_while_independent_runner_is_model_blocked(tmp_path: Path, monkeypatch) -> None:
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    github = MagicMock()
    install_pr_history(github, lambda _repo, number: _pr(number)["head"]["sha"])
    github.get_pull_request_metadata_strict.side_effect = lambda _repo, number: _pr(number)
    engine = AutomationEngine(github, AutomationConfig())
    engine.local_job_store = jobs
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 3, tmp_path / "slots.json")
    engine.invalidations = DurableInvalidationQueue(tmp_path / "invalidations.sqlite3")
    engine.implementation_slots.resolve_owner = MagicMock(side_effect=lambda _kind, data, _github: ImplementationOwner("pr", data["number"]))  # type: ignore[method-assign]
    entered = threading.Event()
    release = threading.Event()

    class BarrierAdapter:
        def authorize_provider_entry(self, _job):
            return True

        def invoke(self, _job):
            entered.set()
            assert release.wait(5)
            return LocalJobExecutionResult(InvocationOutcome.COMPLETED, "ACTION_SUMMARY: repaired")

    runner = LocalJobRunner(
        jobs,
        InvocationAdmissionGate(),
        repository="owner/repo",
        capacity=1,
        adapters={LocalJobKind.PR_MERGE_CONFLICT: BarrierAdapter()},
    )
    monkeypatch.setattr("auto_coder.automation_engine.is_item_closed_on_github", lambda *_args: False)

    with _production_scope(engine), _install_real_offer(engine, github):
        worker = asyncio.create_task(engine._worker_loop("owner/repo", 0, "pr"))
        try:
            await engine.queue.put(Candidate("pr", _pr(17), 0))

            async def first_job_ready() -> None:
                while not any(job.target_number == 17 for job in jobs.discover_unsettled()):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(first_job_ready(), 2)
            assert runner.poll() == 1
            assert await asyncio.to_thread(entered.wait, 2)
            await engine.queue.put(Candidate("pr", _pr(18), 0))
            await asyncio.wait_for(engine.queue.join(), 2)
            first = next(job for job in jobs.discover_unsettled() if job.target_number == 17)
            second = next(job for job in jobs.discover_unsettled() if job.target_number == 18)
            assert first.state is LocalJobState.RUNNING
            assert second.state is LocalJobState.PENDING
            assert engine.implementation_slots.active_execution_ids(ImplementationOwner("pr", 17)) == (first.implementation_execution_id,)
            assert engine.implementation_slots.active_execution_ids(ImplementationOwner("pr", 18)) == (second.implementation_execution_id,)
        finally:
            release.set()
            runner.close(wait=True)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


def test_explicit_pr_entry_retains_one_job_and_target_scoped_runner_ignores_unrelated_work(tmp_path: Path) -> None:
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    github = MagicMock()
    install_pr_history(github, lambda _repo, number: _pr(number)["head"]["sha"])
    github.get_pull_request_metadata_strict.side_effect = lambda _repo, number: _pr(number)
    engine = AutomationEngine(github, AutomationConfig())
    engine.local_job_store = jobs
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 3, tmp_path / "slots.json")
    engine.implementation_slots.resolve_owner = MagicMock(side_effect=lambda _kind, data, _github: ImplementationOwner("pr", data["number"]))  # type: ignore[method-assign]
    engine._check_and_handle_closed_branch = MagicMock(return_value=True)
    engine._create_candidate_from_single = MagicMock(side_effect=lambda _repo, _kind, number, **_kwargs: Candidate("pr", _pr(number), 0))

    entered = threading.Event()
    release = threading.Event()
    invocations = 0

    class TargetAdapter:
        def authorize_provider_entry(self, _job):
            return True

        def invoke(self, _job):
            nonlocal invocations
            invocations += 1
            entered.set()
            assert release.wait(5)
            return LocalJobExecutionResult(InvocationOutcome.COMPLETED, "ACTION_SUMMARY: target repaired")

    explicit_result: dict[str, object] = {}

    def finalizer_factory(_github, _store, wake, _slots):  # type: ignore[no-untyped-def]
        finalizer = MagicMock()
        finalizer.finalize.side_effect = lambda _job_id: wake("owner/repo", 17, "H2")
        return finalizer

    with (
        _production_scope(engine),
        _install_real_offer(engine, github),
        patch(
            "auto_coder.pr_local_job_runtime.build_pr_local_job_adapters",
            return_value={LocalJobKind.PR_MERGE_CONFLICT: TargetAdapter()},
        ),
        patch("auto_coder.pr_local_job_runtime.build_pr_repair_finalizer", side_effect=finalizer_factory),
    ):
        unrelated = engine._process_single_candidate_unified(
            "owner/repo",
            Candidate("pr", _pr(18), 0),
            engine.config,
            origin="worker",
        )
        assert unrelated.repair_result is not None and unrelated.repair_result.local_handoff is not None
        unrelated_id = unrelated.repair_result.local_handoff.job_id

        def process_explicit() -> None:
            explicit_result.update(engine.process_single("owner/repo", "pr", 17, explicit_only=True))

        explicit_thread = threading.Thread(target=process_explicit)
        explicit_thread.start()
        assert entered.wait(2)
        target_jobs = [job for job in jobs.discover_unsettled() if job.target_number == 17]
        assert len(target_jobs) == 1
        target_id = target_jobs[0].job_id
        assert jobs.get(target_id).state is LocalJobState.RUNNING  # type: ignore[union-attr]
        assert jobs.get(unrelated_id).state is LocalJobState.PENDING  # type: ignore[union-attr]
        assert engine.implementation_slots.active_execution_ids(ImplementationOwner("pr", 17)) == (target_jobs[0].implementation_execution_id,)
        repeated = engine.process_single("owner/repo", "pr", 17, explicit_only=True)
        release.set()
        explicit_thread.join(5)
        assert not explicit_thread.is_alive()

    assert explicit_result["errors"] == []
    assert repeated["errors"] == []
    repeated_repair = repeated["repair_result"]
    assert repeated_repair is not None, repeated
    assert repeated_repair.local_handoff is not None
    assert repeated_repair.local_handoff.job_id == target_id
    assert invocations == 1
    assert [job.job_id for job in jobs.discover_unsettled() if job.target_number == 17] == [target_id]
    assert jobs.get(unrelated_id).state is LocalJobState.PENDING  # type: ignore[union-attr]
    invalidation = engine.invalidations.claim("owner/repo")
    assert invalidation is not None and invalidation.identity == EntityIdentity("owner/repo", "pr", 17)
