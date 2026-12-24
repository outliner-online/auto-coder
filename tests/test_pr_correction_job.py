import asyncio
import json
import multiprocessing
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.durable_repair_allowance import RepairAllowanceLedger
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobState, LocalJobStore
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.local_review_repair import LocalReviewRepairClaim, LocalReviewRepairOutcome, LocalReviewRepairRequest, LocalReviewRepairStore, admit_local_repair_allowance
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.pr_correction_job import PRCorrectionJobAdapter, offer_pr_correction_job, resume_pr_correction_publication
from auto_coder.pr_processor import ReviewRepairRouteDecision, ReviewRepairRouteDisposition
from auto_coder.util.gh_cache import PullRequestRoutingMetadata, ReviewThread, ReviewThreadComment


def _request() -> LocalReviewRepairRequest:
    return LocalReviewRepairRequest("owner/repo", 42, "owner/repo", "repair", "head-1", ("root-1",), "bounded prompt")


def _git_repository(tmp_path: Path) -> tuple[Path, str]:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init"], cwd=repository, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
    (repository / "tracked.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repository, check=True, capture_output=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()
    return repository, head


def _wait_for(predicate, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _offer_in_child(job_path: str, repair_path: str, allowance_path: str, output) -> None:
    request = _request()
    job = offer_pr_correction_job(
        request,
        "codex",
        store=LocalJobStore(Path(job_path)),
        repair_store=LocalReviewRepairStore(Path(repair_path)),
        allowance_ledger=RepairAllowanceLedger(Path(allowance_path)),
    )
    output.put(job.job_id if job is not None else "")


def test_offer_is_durable_and_replay_does_not_consume_another_generation(tmp_path: Path) -> None:
    request = _request()
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    authority, reason = admit_local_repair_allowance(request, ledger)
    assert authority is not None, reason

    first = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    second = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)

    assert first is not None and second is not None
    assert first.job_id == second.job_id
    assert first.state is LocalJobState.PENDING
    assert first.kind is LocalJobKind.PR_REVIEW_CORRECTION
    assert first.owner_generation == authority.generation_id
    assert repairs.get(request).local_job_id == first.job_id  # type: ignore[union-attr]


@pytest.mark.parametrize("marker_count", [0, 1, 2])
def test_adapter_revalidates_exact_head_route_and_allowance_before_entry(tmp_path: Path, marker_count: int) -> None:
    github = MagicMock()
    github.get_pr_automation_history_strict.return_value = PRCommitHistory("head-1", 1, (PRCommit("head-1", "Existing candidate"),))
    github.get_pull_request_routing_metadata_strict.return_value = PullRequestRoutingMetadata("https://api.github.com", "owner/repo", 42, "open", "<!-- auto-coder:local-llm -->", "owner/repo", "repair", "head-1")
    thread = ReviewThread(id="thread-1", comments=[ReviewThreadComment(database_id=1, body="fix")])
    github.get_pr_review_threads_strict.return_value = [thread]
    from auto_coder.pr_processor import _review_feedback_identity

    request = LocalReviewRepairRequest("owner/repo", 42, "owner/repo", "repair", "head-1", (_review_feedback_identity("owner/repo#42:local:", thread, 0),), "bounded prompt")
    jobs = LocalJobStore(tmp_path / "jobs-current.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs-current.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance-current.sqlite3")
    assert admit_local_repair_allowance(request, ledger)[0] is not None
    job = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    assert job is not None
    executor_factory = MagicMock(return_value=MagicMock())
    adapter = PRCorrectionJobAdapter(github, executor_factory)
    route = ReviewRepairRouteDecision(ReviewRepairRouteDisposition.LOCAL_REQUIRED, "local", github.get_pull_request_routing_metadata_strict.return_value)

    with (
        patch("auto_coder.pr_correction_job.local_review_repair_db_path", return_value=repairs.path),
        patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.pr_processor._select_review_repair_route", return_value=route),
        patch("auto_coder.pr_processor._revalidate_local_review_repair_route", return_value=route),
    ):
        assert adapter.authorize_provider_entry(job) is True
        executor_factory.assert_called_once_with("codex", request)
        from auto_coder.review_adjudication import Decision, render_decision
        from auto_coder.review_feedback_marker import REVIEW_GUIDANCE_MARKER

        envelope = render_decision(Decision("decision", "context", "a" * 40, "digest", "UPHOLD", "FIX", (), "bounded correction", "chatgpt-assisted"))
        thread.comments[0].body = envelope + ("\n" + REVIEW_GUIDANCE_MARKER) * marker_count
        assert adapter.authorize_provider_entry(job) is False
        executor_factory.assert_called_once_with("codex", request)
        thread.comments[0].body = "fix"
        github.get_pull_request_routing_metadata_strict.return_value = PullRequestRoutingMetadata("https://api.github.com", "owner/repo", 42, "open", "<!-- auto-coder:local-llm -->", "owner/repo", "repair", "head-2")
        assert adapter.authorize_provider_entry(job) is False
        github.get_pull_request_routing_metadata_strict.return_value = route.evidence
        thread.comments.append(ReviewThreadComment(database_id=2, body="<!-- auto-coder-review-addressed:v1 -->"))
        assert adapter.authorize_provider_entry(job) is False


def test_publication_pending_result_resumes_without_another_model_invocation(tmp_path: Path) -> None:
    request = _request()
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    authority, reason = admit_local_repair_allowance(request, ledger)
    assert authority is not None, reason
    job = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    assert job is not None
    retained = replace(job, result_reference="artifact-1", owner_generation=authority.generation_id)
    artifact = SimpleNamespace(output=json.dumps({"phase": "publication_pending"}))

    with (
        patch.object(jobs, "get_result_artifact", return_value=artifact),
        patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.pr_correction_job.local_review_repair_db_path", return_value=repairs.path),
        patch(
            "auto_coder.pr_correction_job.execute_local_review_repair",
            return_value=LocalReviewRepairOutcome("awaiting_validation", "published", executed=True, published=True),
        ) as resume,
    ):
        assert resume_pr_correction_publication(retained, jobs, github_client=MagicMock()) == "awaiting_validation"

    assert "executor" not in resume.call_args.kwargs


def test_authority_is_revalidated_after_worktree_preparation_before_model_entry(tmp_path: Path, monkeypatch) -> None:
    repository, head = _git_repository(tmp_path)
    monkeypatch.chdir(repository)
    request = replace(_request(), head_sha=head)
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    assert admit_local_repair_allowance(request, ledger)[0] is not None
    job = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    assert job is not None
    current = True
    executor = MagicMock(return_value="ACTION_SUMMARY: changed")

    class ChangingAuthorityAdapter(PRCorrectionJobAdapter):
        def _authority_is_current(self, _job) -> bool:
            return current

    adapter = ChangingAuthorityAdapter(MagicMock(), MagicMock(return_value=executor), jobs)
    real_run = subprocess.run

    def change_after_preparation(command, **kwargs):
        nonlocal current
        result = real_run(command, **kwargs)
        if command[:3] == ["git", "worktree", "add"]:
            current = False
        return result

    runner = LocalJobRunner(jobs, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter})
    with (
        patch("auto_coder.pr_correction_job.LocalReviewRepairStore", return_value=repairs),
        patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.local_review_repair.subprocess.run", side_effect=change_after_preparation),
    ):
        assert runner.poll() == 1
        _wait_for(lambda: runner.active_count() == 0)

    retained = jobs.get(job.job_id)
    assert retained is not None and retained.state is LocalJobState.PENDING
    assert retained.provider_entered is False
    repair = repairs.get(request)
    assert repair is not None and repair.phase == "not_started" and repair.invocation_entered is False
    generation = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number).get_outstanding_generation()
    assert generation is not None and generation.lifecycle_state.value == "RESERVED"
    assert generation.delivery_attempts == ()
    executor.assert_not_called()
    runner.close()


def test_post_preparation_authority_exception_keeps_original_job_retryable(tmp_path: Path, monkeypatch) -> None:
    repository, head = _git_repository(tmp_path)
    monkeypatch.chdir(repository)
    request = replace(_request(), head_sha=head)
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    assert admit_local_repair_allowance(request, ledger)[0] is not None
    job = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    assert job is not None
    executor = MagicMock(return_value="ACTION_SUMMARY: no change")
    authorization_reads = 0
    unavailable = True

    class TransientAuthorityAdapter(PRCorrectionJobAdapter):
        def _authority_is_current(self, _job) -> bool:
            nonlocal authorization_reads
            authorization_reads += 1
            if unavailable and authorization_reads == 2:
                raise RuntimeError("transient GitHub read failure")
            return True

    adapter = TransientAuthorityAdapter(MagicMock(), MagicMock(return_value=executor), jobs)
    runner = LocalJobRunner(jobs, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter})
    with (
        patch("auto_coder.pr_correction_job.LocalReviewRepairStore", return_value=repairs),
        patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
    ):
        assert runner.poll() == 1
        _wait_for(lambda: runner.active_count() == 0)
        retained = jobs.get(job.job_id)
        assert retained is not None and retained.state is LocalJobState.PENDING
        assert retained.provider_entered is False
        generation = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number).get_outstanding_generation()
        assert generation is not None and generation.delivery_attempts == ()
        executor.assert_not_called()

        unavailable = False
        assert runner.poll() == 1
        _wait_for(lambda: runner.active_count() == 0)

    completed = jobs.get(job.job_id)
    assert completed is not None and completed.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    assert completed.owner_generation == job.owner_generation
    executor.assert_called_once()
    runner.close()


def test_worktree_preparation_failure_retries_same_job_and_invokes_model_once(tmp_path: Path, monkeypatch, _use_real_sleep) -> None:
    repository, head = _git_repository(tmp_path)
    monkeypatch.chdir(repository)
    request = replace(_request(), head_sha=head)
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    assert admit_local_repair_allowance(request, ledger)[0] is not None
    job = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    assert job is not None
    executor = MagicMock(return_value="ACTION_SUMMARY: no change")

    class CurrentAuthorityAdapter(PRCorrectionJobAdapter):
        def _authority_is_current(self, _job) -> bool:
            return True

    adapter = CurrentAuthorityAdapter(MagicMock(), MagicMock(return_value=executor), jobs)
    real_run = subprocess.run
    failed_once = False

    def fail_first_preparation(command, **kwargs):
        nonlocal failed_once
        if command[:3] == ["git", "worktree", "add"] and not failed_once:
            failed_once = True
            return subprocess.CompletedProcess(command, 1, "", "transient worktree failure")
        return real_run(command, **kwargs)

    runner = LocalJobRunner(jobs, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter})
    with (
        patch("auto_coder.pr_correction_job.LocalReviewRepairStore", return_value=repairs),
        patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.local_review_repair.subprocess.run", side_effect=fail_first_preparation),
    ):
        try:
            assert runner.poll() == 1
            _wait_for(lambda: runner.active_count() == 0)
            first = jobs.get(job.job_id)
            assert first is not None and first.state is LocalJobState.PENDING and not first.provider_entered
            first_repair = repairs.get(request)
            assert first_repair is not None and first_repair.phase == "not_started"
            replay = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
            assert replay is not None and replay.job_id == job.job_id
            assert repairs.get(request).incarnation == first_repair.incarnation  # type: ignore[union-attr]
            assert runner.poll() == 1
        finally:
            # Finish real Git work and cleanup before restoring the patched stores.
            runner.close(wait=True)

    completed = jobs.get(job.job_id)
    assert completed is not None and completed.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    assert completed.provider_entered is True
    executor.assert_called_once()
    assert completed.upstream_attempt == request.attempt_id
    assert completed.owner_generation == job.owner_generation


def test_restart_recovers_publication_checkpoint_before_runner_artifact(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    request = _request()
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    assert admit_local_repair_allowance(request, ledger)[0] is not None
    job = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    assert job is not None
    claim = jobs.claim(job.job_id, "process:999999:1")
    assert claim is not None and claim.acquired
    assert jobs.mark_provider_entered(claim)
    incarnation = int(job.upstream_incarnation.split(":", 1)[0])
    repair_claim = LocalReviewRepairClaim(True, "executing", request.attempt_id, incarnation)
    assert repairs.transition(request, repair_claim, "publication_pending", result_sha="commit-2", workspace_path="/retained")
    engine = AutomationEngine(MagicMock(), AutomationConfig())
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def wake(completed) -> None:
        future = asyncio.run_coroutine_threadsafe(engine.invalidate_entity(completed.repository, "pr", completed.target_number), loop_holder["loop"])
        assert future.result(2)

    adapter = PRCorrectionJobAdapter(MagicMock(), MagicMock(), jobs)
    runner = LocalJobRunner(
        jobs,
        InvocationAdmissionGate(),
        repository="owner/repo",
        capacity=1,
        adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter},
        completion_wake=wake,
    )
    recovered = LocalReviewRepairOutcome("awaiting_validation", "published retained commit", executed=True, published=True)

    async def scenario() -> None:
        loop_holder["loop"] = asyncio.get_running_loop()
        with (
            patch("auto_coder.pr_correction_job.LocalReviewRepairStore", return_value=repairs),
            patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
            patch("auto_coder.pr_correction_job.execute_local_review_repair", return_value=recovered) as resume,
            patch("auto_coder.local_job_runner.runner_owner_alive", return_value=False),
        ):
            assert runner.poll() == 0
            for _ in range(200):
                if engine.invalidations.pending_count("owner/repo") == 1:
                    break
                await asyncio.sleep(0.01)
            queued = await asyncio.wait_for(engine.queue.get_for_type("pr"), 1)
            assert queued.data["number"] == request.pr_number
            engine.queue.task_done()
        resume.assert_called_once()
        assert "executor" not in resume.call_args.kwargs

    asyncio.run(scenario())

    retained = jobs.get(job.job_id)
    assert retained is not None and retained.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    artifact = jobs.get_result_artifact(retained.result_reference)
    assert artifact is not None and json.loads(artifact.output)["phase"] == "awaiting_validation"
    assert engine.invalidations.pending_count("owner/repo") == 1
    runner.close()


def test_restart_recovers_published_checkpoint_before_runner_artifact(tmp_path: Path, monkeypatch) -> None:
    request = _request()
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    authority, reason = admit_local_repair_allowance(request, ledger)
    assert authority is not None, reason
    job = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    assert job is not None
    claim = jobs.claim(job.job_id, "process:999999:1")
    assert claim is not None and claim.acquired
    assert jobs.mark_provider_entered(claim)
    repair_claim = LocalReviewRepairClaim(True, "executing", request.attempt_id, int(job.upstream_incarnation.split(":", 1)[0]))
    assert repairs.mark_invocation_entered(request, repair_claim, local_job_id=job.job_id)
    authority.mark_invocation()
    assert repairs.transition(request, repair_claim, "awaiting_validation", result_sha="published-sha")
    wake = MagicMock()
    adapter = PRCorrectionJobAdapter(MagicMock(), MagicMock(), jobs)
    runner = LocalJobRunner(
        jobs,
        InvocationAdmissionGate(),
        repository="owner/repo",
        capacity=1,
        adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter},
        completion_wake=wake,
    )

    with (
        patch("auto_coder.pr_correction_job.LocalReviewRepairStore", return_value=repairs),
        patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
        patch("auto_coder.pr_correction_job.execute_local_review_repair") as execute,
        patch("auto_coder.local_job_runner.runner_owner_alive", return_value=False),
    ):
        assert runner.poll() == 0
        _wait_for(lambda: wake.call_count == 1)

    execute.assert_not_called()
    recovered = jobs.get(job.job_id)
    assert recovered is not None and recovered.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    artifact = jobs.get_result_artifact(recovered.result_reference)
    assert artifact is not None and json.loads(artifact.output)["phase"] == "awaiting_validation"
    generation = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number).get_outstanding_generation()
    assert generation is not None and generation.lifecycle_state.value == "PENDING_REVALIDATION"
    runner.close()


def test_dead_submitter_replay_preserves_pending_job_ownership(tmp_path: Path) -> None:
    request = _request()
    job_path = tmp_path / "jobs.sqlite3"
    repair_path = tmp_path / "repairs.sqlite3"
    allowance_path = tmp_path / "allowance.sqlite3"
    ledger = RepairAllowanceLedger(allowance_path)
    authority, reason = admit_local_repair_allowance(request, ledger)
    assert authority is not None, reason
    context = multiprocessing.get_context("fork")
    output = context.Queue()
    process = context.Process(target=_offer_in_child, args=(str(job_path), str(repair_path), str(allowance_path), output))
    process.start()
    process.join(5)
    assert process.exitcode == 0
    job_id = output.get(timeout=1)
    jobs = LocalJobStore(job_path)
    repairs = LocalReviewRepairStore(repair_path)
    original = jobs.get(job_id)
    original_repair = repairs.get(request)
    assert original is not None and original_repair is not None

    replay = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)

    assert replay is not None and replay.job_id == original.job_id
    retained = repairs.get(request)
    assert retained is not None
    assert retained.local_job_id == original_repair.local_job_id
    assert retained.incarnation == original_repair.incarnation
    assert replay.owner_generation == authority.generation_id

    class CurrentAuthorityAdapter(PRCorrectionJobAdapter):
        def _authority_is_current(self, _job) -> bool:
            return True

    runner = LocalJobRunner(
        jobs,
        InvocationAdmissionGate(),
        repository="owner/repo",
        capacity=1,
        adapters={LocalJobKind.PR_REVIEW_CORRECTION: CurrentAuthorityAdapter(MagicMock(), MagicMock(return_value=MagicMock()), jobs)},
    )
    with (
        patch("auto_coder.pr_correction_job.LocalReviewRepairStore", return_value=repairs),
        patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
        patch(
            "auto_coder.pr_correction_job.execute_local_review_repair",
            return_value=LocalReviewRepairOutcome("completed_no_change", "completed", executed=True),
        ) as execute,
    ):
        assert runner.poll() == 1
        _wait_for(lambda: runner.active_count() == 0)
    execute.assert_called_once()
    assert jobs.get(job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING  # type: ignore[union-attr]
    runner.close()


def test_engine_completion_wake_invalidates_pr_before_settling_job(tmp_path: Path, monkeypatch) -> None:
    """The engine's production completion callback durably wakes validation first."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "repairs.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    request = _request()
    assert admit_local_repair_allowance(request, ledger)[0] is not None
    job = offer_pr_correction_job(request, "codex", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    assert job is not None
    claim = jobs.claim(job.job_id, "test-runner")
    assert claim is not None and claim.acquired
    assert jobs.mark_provider_entered(claim)
    artifact = jobs.persist_result_artifact(
        claim,
        InvocationOutcome.COMPLETED,
        json.dumps({"phase": "awaiting_validation", "published": True, "result_sha": "head-2"}),
    )
    assert artifact is not None
    assert jobs.record_result(claim, InvocationOutcome.COMPLETED, artifact.artifact_id)
    assert jobs.mark_downstream_pending(claim)

    captured: dict[str, object] = {}

    class CapturingRunner:
        def __init__(self, store, gate, **kwargs):
            assert store is jobs
            assert kwargs["repository"] == "owner/repo"
            captured["wake"] = kwargs["completion_wake"]

        def poll(self) -> int:
            return 0

    engine = AutomationEngine(MagicMock(), AutomationConfig())
    monkeypatch.setattr("auto_coder.automation_engine.LocalJobStore", lambda: jobs)
    monkeypatch.setattr("auto_coder.automation_engine.LocalJobRunner", CapturingRunner)
    monkeypatch.setattr(engine.invalidations, "recover", MagicMock(side_effect=RuntimeError("captured")))
    monkeypatch.setattr("auto_coder.automation_engine.resume_pr_correction_publication", MagicMock(), raising=False)

    async def scenario() -> None:
        before = set(asyncio.all_tasks())
        with patch("auto_coder.pr_correction_job.resume_pr_correction_publication", return_value="awaiting_validation"):
            try:
                await engine.start_automation("owner/repo", concurrency=1)
            except RuntimeError as exc:
                assert str(exc) == "captured"
            wake = captured["wake"]
            assert callable(wake)
            assert jobs.get(job.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING  # type: ignore[union-attr]
            assert engine.invalidations.pending_count("owner/repo") == 0
            await asyncio.to_thread(wake, jobs.get(job.job_id))
            queued = await asyncio.wait_for(engine.queue.get_for_type("pr"), 1)
            assert queued.data["number"] == 42
            assert queued.invalidation_generation is not None
            engine.queue.task_done()
        spawned = set(asyncio.all_tasks()) - before
        for task in spawned:
            task.cancel()
        await asyncio.gather(*spawned, return_exceptions=True)

    asyncio.run(scenario())

    settled = jobs.get(job.job_id)
    assert settled is not None and settled.state is LocalJobState.SETTLED
    assert engine.invalidations.pending_count("owner/repo") == 1
    effect = jobs.get_effect(job.job_id, claim.record.execution_incarnation, "pr-validation-wake")
    assert effect is not None and effect.state == "completed"


def test_production_delegate_rejects_foreign_head_before_allowance_or_job_acceptance() -> None:
    from auto_coder.pr_processor import _delegate_cloud_review_thread_repair

    github = MagicMock()
    evidence = PullRequestRoutingMetadata(
        "https://api.github.com",
        "owner/repo",
        42,
        "open",
        "<!-- auto-coder:local-llm -->",
        "fork-owner/repo",
        "repair",
        "head-1",
    )
    route = ReviewRepairRouteDecision(ReviewRepairRouteDisposition.LOCAL_REQUIRED, "explicit local", evidence)
    pr_data = {
        "number": 42,
        "state": "open",
        "body": evidence.body,
        "head": {"ref": evidence.head_ref, "sha": evidence.head_sha, "repo": {"full_name": evidence.head_repository}},
        "base": {"ref": "main"},
    }

    with (
        patch("auto_coder.pr_processor._select_review_repair_route", return_value=route),
        patch("auto_coder.pr_processor._revalidate_local_review_repair_route", return_value=route),
        patch("auto_coder.local_review_repair.admit_local_repair_allowance") as allowance,
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as offer,
    ):
        result = _delegate_cloud_review_thread_repair("owner/repo", pr_data, github, (), AutomationConfig())

    assert result.local_phase == "not_admitted"
    assert "foreign-head" in result[0]
    allowance.assert_not_called()
    offer.assert_not_called()


def test_single_pr_worker_hands_off_second_correction_while_first_backend_is_blocked(tmp_path: Path, monkeypatch) -> None:
    """One production PR worker reaches the real delegate twice without waiting for model completion."""
    from auto_coder.local_job_handoff import LocalJobRecord
    from auto_coder.local_review_repair import local_review_repair_db_path
    from auto_coder.pr_processor import _delegate_cloud_review_thread_repair, _review_feedback_identity

    repository = "owner/repo"
    local_marker = "<!-- auto-coder:local-llm -->"
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    jobs = LocalJobStore()
    repairs = LocalReviewRepairStore(local_review_repair_db_path(repository))
    ledger = RepairAllowanceLedger()
    release = threading.Event()
    github = MagicMock()

    targets = {number: PullRequestRoutingMetadata("https://api.github.com", repository, number, "open", local_marker, repository, f"repair-{number}", f"head-{number}") for number in (41, 42)}
    threads = {number: ReviewThread(id=f"thread-{number}", comments=[ReviewThreadComment(database_id=number, author_login="reviewer", body=f"fix-{number}")]) for number in targets}
    github.get_pull_request_routing_metadata_strict.side_effect = lambda _repo, number: targets[number]
    github.get_pr_review_threads_strict.side_effect = lambda _repo, number: [threads[number]]
    github.get_pr_automation_history_strict.side_effect = lambda _repo, number: PRCommitHistory(targets[number].head_sha, 1, (PRCommit(targets[number].head_sha, "Existing candidate"),))
    offered: dict[int, LocalJobRecord | None] = {}

    def offer(request: LocalReviewRepairRequest, backend: str) -> LocalJobRecord | None:
        accepted = offer_pr_correction_job(request, backend)
        assert request.pr_number not in offered, f"Repeated local offer for PR #{request.pr_number}"
        offered[request.pr_number] = accepted
        return accepted

    monkeypatch.setattr("auto_coder.pr_correction_job.offer_pr_correction_job", offer)
    monkeypatch.setattr("auto_coder.local_review_repair.select_local_review_repair_candidates", lambda *_: ["codex"])
    monkeypatch.setattr("auto_coder.automation_engine.is_item_closed_on_github", lambda *_: False)
    engine = AutomationEngine(github, AutomationConfig())

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        processed: dict[int, asyncio.Future[None]] = {number: loop.create_future() for number in targets}
        entered = asyncio.Event()

        def delegate(_repo, candidate: Candidate, **_kwargs) -> CandidateProcessingResult:
            number = int(candidate.data["number"])
            try:
                result = _delegate_cloud_review_thread_repair(repository, candidate.data, github, (threads[number],), AutomationConfig())
                assert result.deferred and result.local_phase == "pending", list(result)
            except Exception as exc:
                loop.call_soon_threadsafe(processed[number].set_exception, exc)
                raise
            loop.call_soon_threadsafe(processed[number].set_result, None)
            return CandidateProcessingResult(type="pr", number=number, success=True)

        def barrier_executor(request: LocalReviewRepairRequest, _worktree: str) -> str:
            assert request.pr_number == 41
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10), "Test did not release the first backend"
            return "ACTION_SUMMARY: corrected"

        def execute_at_provider_entry(actual, *, executor, provider_entry_authorizer, provider_entry_checkpoint, **_kwargs):
            assert provider_entry_authorizer()
            assert provider_entry_checkpoint()
            executor(actual, str(tmp_path))
            return LocalReviewRepairOutcome("awaiting_validation", "published", executed=True, published=True)

        monkeypatch.setattr(engine, "_process_single_candidate", delegate)
        monkeypatch.setattr("auto_coder.pr_correction_job.execute_local_review_repair", execute_at_provider_entry)
        runner = LocalJobRunner(
            jobs,
            InvocationAdmissionGate(),
            repository=repository,
            capacity=1,
            adapters={LocalJobKind.PR_REVIEW_CORRECTION: PRCorrectionJobAdapter(github, lambda *_: barrier_executor, jobs)},
        )
        worker = asyncio.create_task(engine._worker_loop(repository, 0, "pr"))
        try:
            for number, target in targets.items():
                await engine.queue.put(
                    Candidate(
                        type="pr",
                        data={"number": number, "state": "open", "body": local_marker, "head": {"ref": target.head_ref, "sha": target.head_sha}, "base": {"ref": "main"}},
                        priority=0,
                    )
                )
                await asyncio.wait_for(asyncio.shield(processed[number]), 5)
                if number == 41:
                    assert runner.poll() == 1
                    await asyncio.wait_for(entered.wait(), 5)
            await asyncio.wait_for(engine.queue.join(), 5)
            assert set(offered) == {41, 42}
            first = offered[41]
            second = offered[42]
            assert first is not None and second is not None
            running = jobs.get(first.job_id)
            pending = jobs.get(second.job_id)
            assert running is not None and running.state is LocalJobState.RUNNING and running.provider_entered
            assert pending is not None and pending.state is LocalJobState.PENDING and not pending.provider_entered
            assert not release.is_set()
            for offer_record in (first, second):
                request = PRCorrectionJobAdapter._request(offer_record)
                identity = _review_feedback_identity(f"{repository}#{request.pr_number}:local:", threads[request.pr_number], 0)
                assert request.feedback_identities == (identity,)
                repair = repairs.get(request)
                assert repair is not None and repair.local_job_id == offer_record.job_id
                generation = ledger.get_snapshot("https://api.github.com", repository, request.pr_number).get_outstanding_generation()
                assert generation is not None and generation.generation_id == offer_record.owner_generation
                assert generation.bundle_reference == request.attempt_id
            replay = offer_pr_correction_job(PRCorrectionJobAdapter._request(first), "codex")
            assert replay is not None and replay.job_id == first.job_id
            assert len([record for record in jobs.discover_unsettled() if record.target_number == 41]) == 1
        finally:
            release.set()
            worker.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 5)
            finally:
                runner.close(wait=True)

    asyncio.run(scenario())
