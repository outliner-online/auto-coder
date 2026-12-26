"""Retained PR repairs survive controller death and lost execution records."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, ExplicitTargetOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore
from auto_coder.local_job_runner import LocalJobExecutionResult
from auto_coder.pr_repair_dispatch import RepairKind
from auto_coder.process_identity import ProcessIdentity
from tests.pr_automation_fakes import install_pr_history
from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail
from tests.test_local_pr_repair_engine_entry import _install_real_offer, _pr, _production_scope
from tests.test_local_pr_repair_job import snapshot


@pytest.fixture
def runtime_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))


@pytest.mark.parametrize("kind", [LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_MERGE_CONFLICT, LocalJobKind.PR_REVIEW_CORRECTION])
@pytest.mark.parametrize("state", list(LocalJobState))
def test_dead_pr_controller_retains_every_unsettled_job_execution(runtime_root, monkeypatch: pytest.MonkeyPatch, kind: LocalJobKind, state: LocalJobState) -> None:
    slots = ImplementationSlotRepository("owner/repo", 2)
    monkeypatch.setattr(slots, "_current_process_identity", lambda: ProcessIdentity(1, "old-boot", 10))
    monkeypatch.setattr(slots, "_read_process_identity", lambda pid: ProcessIdentity(pid, "old-boot", 10))
    owner = ImplementationOwner("issue", 10)
    execution = slots.start_execution(owner, implementation_pr=17)
    unrelated = slots.start_execution(ImplementationOwner("pr", 18))
    assert execution is not None and unrelated is not None
    store = LocalJobStore()
    offered = LocalJobOffer(kind, "owner/repo", 17, "attempt", "codex", "repair", execution)
    with store._connect() as connection:
        store._insert(connection, offered, "incarnation")
        store._insert(connection, LocalJobOffer(kind, "foreign/repo", 18, "foreign-attempt", "codex", "foreign repair", unrelated), "foreign-incarnation")
        connection.execute("UPDATE local_jobs SET state=? WHERE job_id=?", (state.value, offered.job_id))
        connection.commit()
    monkeypatch.setattr(slots, "_read_process_identity", lambda pid: ProcessIdentity(pid, "new-boot", 20))

    removed = slots.reclaim_stale_executions()

    assert set(removed) == ({execution, unrelated} if state is LocalJobState.SETTLED else {unrelated})
    assert slots.active_execution_ids(owner) == (() if state is LocalJobState.SETTLED else (execution,))
    assert slots.owner_incarnation(owner) is not None
    assert LocalJobStore().retained_execution_ids("foreign/repo") == frozenset({unrelated})


@pytest.fixture(params=[("pr", RepairKind.CI_FAILURE), ("issue", RepairKind.CI_FAILURE), ("pr", RepairKind.MERGE_CONFLICT), ("issue", RepairKind.MERGE_CONFLICT)])
def pending_repair(runtime_root, request):
    github = MagicMock()
    github.get_pull_request_metadata_strict.side_effect = lambda _repo, number: _pr(number)
    install_pr_history(github, lambda _repo, number: _pr(number)["head"]["sha"])
    store = LocalJobStore()
    slots = ImplementationSlotRepository("owner/repo", 3)
    owner_kind, repair_kind = request.param
    owner = ImplementationOwner(owner_kind, 10 if owner_kind == "issue" else 17)

    def engine() -> AutomationEngine:
        result = AutomationEngine(github, AutomationConfig())
        result.local_job_store = store
        result.implementation_slots = slots
        slots.resolve_owner = MagicMock(return_value=owner)
        result._check_and_handle_closed_branch = MagicMock(return_value=True)
        result._create_candidate_from_single = MagicMock(side_effect=lambda _repo, _kind, number, **_kwargs: Candidate("pr", _pr(number), 0))
        return result

    initial = engine()
    observed = snapshot()
    authority = CIRepairAuthority(True, "current head failure", "H17", replace(observed, subject=replace(observed.subject, head_sha="H17")))
    with _production_scope(initial), _install_real_offer(initial, github, repair_kind, authority):
        result = initial._process_single_candidate_unified("owner/repo", Candidate("pr", _pr(17), 0), initial.config, origin="worker")
    assert result.repair_result is not None and result.repair_result.local_handoff is not None
    job = store.get(result.repair_result.local_handoff.job_id)
    assert job is not None and job.state is LocalJobState.PENDING and not job.provider_entered
    return engine(), slots, owner, job


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("execution_missing", [False, True])
@patch("auto_coder.dashboard.ui")
def test_explicit_restart_runs_only_original_pr_job_and_reaches_mounted_detail(mock_ui, pending_repair, force: bool, execution_missing: bool) -> None:
    engine, slots, owner, original = pending_repair
    store = engine.local_job_store
    incarnation = slots.owner_incarnation(owner)
    if execution_missing:
        # Reproduce #5752: the old controller already reclaimed this ID.
        slots.finish_execution(owner, original.implementation_execution_id)
    invoked = []

    class Adapter:
        def authorize_provider_entry(self, job):
            assert slots.active_execution_ids(owner) == (original.implementation_execution_id,)
            return True

        def invoke(self, job):
            invoked.append(job.job_id)
            return LocalJobExecutionResult(InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")

    traces = get_trace_collector()
    traces.clear()
    with (
        _production_scope(engine),
        patch("auto_coder.automation_engine.process_pull_request", side_effect=AssertionError("retained repair must not be offered again")) as process,
        patch("auto_coder.pr_local_job_runtime.build_pr_local_job_adapters", return_value={original.kind: Adapter()}),
    ):
        result = engine.process_single("owner/repo", "pr", 17, explicit_only=True, force=force)

    process.assert_not_called()
    assert result["errors"] == []
    assert result["target_outcome"] == ExplicitTargetOutcome.DEFERRED.value
    assert invoked == [original.job_id]
    assert result["repair_result"].local_handoff.job_id == original.job_id
    assert result["repair_result"].local_handoff.implementation_execution_id == original.implementation_execution_id
    retained = store.get(original.job_id)
    assert retained is not None and retained.state is LocalJobState.SETTLED
    assert retained.invocation_outcome is InvocationOutcome.CANNOT_FIX
    assert slots.active_execution_ids(owner) == ()
    assert slots.owner_incarnation(owner) == incarnation
    with store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM local_jobs").fetchone()[0] == 1
    events = [event for event in traces.get_snapshot(repository="owner/repo", item_type="pr", item_number=17).events if event.stage_id == "pr.repair-delegation"]
    assert len(events) == 1
    assert events[0].outcome == Outcome.DEFERRED.value
    assert events[0].facts["admission_status"] == "retained"
    assert events[0].facts["job_id"] == original.job_id
    assert events[0].facts["execution_restored"] is execution_missing
    diagram = _mounted_detail(mock_ui, "pr", 17)
    _assert_required_stage_visible(diagram, "local repair admission")
    assert "outcome: deferred" in diagram


@pytest.mark.parametrize("condition", ["running", "entered", "missing_owner", "different_owner", "competing_execution", "provider_session", "missing_claim"])
def test_missing_execution_refuses_uncertain_or_competing_authority(pending_repair, condition: str) -> None:
    engine, slots, owner, original = pending_repair
    store = engine.local_job_store
    slots.finish_execution(owner, original.implementation_execution_id)
    if condition == "running":
        assert store.claim(original.job_id) is not None
    elif condition == "entered":
        with store._connect() as connection:
            connection.execute("UPDATE local_jobs SET provider_entered=1 WHERE job_id=?", (original.job_id,))
            connection.commit()
    elif condition == "missing_owner":
        slots.release(owner)
    elif condition == "different_owner":
        slots.resolve_owner = MagicMock(return_value=ImplementationOwner("pr", 19))
        assert slots.reserve_new(ImplementationOwner("pr", 19))
    elif condition == "competing_execution":
        assert slots.start_execution(owner) is not None
    elif condition == "provider_session":
        slots.record_provider_session(owner, "competing-session")
    elif condition == "missing_claim":
        with store._connect() as connection:
            connection.execute("DELETE FROM local_pr_repair_claims WHERE job_id=?", (original.job_id,))
            connection.commit()
    before = slots.storage_path.read_bytes()
    with _production_scope(engine), patch("auto_coder.automation_engine.process_pull_request") as process:
        result = engine._process_single_candidate_unified("owner/repo", Candidate("pr", _pr(17), 0), engine.config, explicit_only=True, force=True, origin="explicit-single-target")
    process.assert_not_called()
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert result.repair_result is None
    assert result.target_reason == "Cannot attach explicit processing to retained PR repair authority or execution"
    assert slots.storage_path.read_bytes() == before
    assert store.get(original.job_id).implementation_execution_id == original.implementation_execution_id


def test_restore_rejects_foreign_job_and_wrong_issue_membership(pending_repair) -> None:
    _engine, slots, owner, job = pending_repair
    slots.finish_execution(owner, job.implementation_execution_id)
    assert slots.restore_local_pr_repair_execution(replace(job, repository="foreign/repo"), owner) is False
    unrelated = ImplementationOwner("issue", 19)
    assert slots.reserve_new(unrelated)
    assert slots.restore_local_pr_repair_execution(job, unrelated) is False
    assert slots.active_execution_ids(owner) == ()
    assert slots.active_execution_ids(unrelated) == ()


@patch("auto_coder.dashboard.ui")
def test_changed_base_retires_unentered_job_and_executes_fresh_repair(mock_ui, pending_repair) -> None:
    engine, slots, owner, original = pending_repair
    store = engine.local_job_store
    incarnation = slots.owner_incarnation(owner)
    changed = _pr(17)
    if original.kind is LocalJobKind.PR_CI_FAILURE:
        changed["base"]["sha"] = "B2"
    engine.github.get_pull_request_metadata_strict.side_effect = lambda *_: changed
    engine._create_candidate_from_single.side_effect = lambda *_args, **_kwargs: Candidate("pr", changed, 0)
    observed = snapshot()
    authority = CIRepairAuthority(True, "current head failure", "H17", replace(observed, subject=replace(observed.subject, head_sha="H17")))
    invoked = []

    class Adapter:
        def authorize_provider_entry(self, job):
            return True

        def invoke(self, job):
            invoked.append(job.job_id)
            return LocalJobExecutionResult(InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")

    kind = RepairKind.CI_FAILURE if original.kind is LocalJobKind.PR_CI_FAILURE else RepairKind.MERGE_CONFLICT
    traces = get_trace_collector()
    traces.clear()
    with (
        _production_scope(engine),
        _install_real_offer(engine, engine.github, kind, authority, base_tip="B2"),
        patch("auto_coder.pr_local_job_runtime.build_pr_local_job_adapters", return_value={original.kind: Adapter()}),
    ):
        result = engine.process_single("owner/repo", "pr", 17, explicit_only=True, force=True)

    assert result["errors"] == []
    assert result["target_outcome"] == ExplicitTargetOutcome.DEFERRED.value
    assert len(invoked) == 1 and invoked[0] != original.job_id
    old = store.get(original.job_id)
    assert old.state is LocalJobState.SETTLED
    assert not old.provider_entered and old.invocation_outcome is None
    assert store.get_pr_repair_claim(invoked[0]).base_identity == "B2"
    assert store.get(invoked[0]).state is LocalJobState.SETTLED
    assert slots.active_execution_ids(owner) == ()
    assert slots.owner_incarnation(owner) == incarnation
    events = [event for event in traces.get_snapshot(repository="owner/repo", item_type="pr", item_number=17).events if event.stage_id == "pr.repair-delegation"]
    superseded = [event for event in events if event.facts.get("admission_status") == "superseded"]
    assert len(superseded) == 1
    assert superseded[0].facts["job_id"] == original.job_id
    assert superseded[0].facts["provider_started"] is False
    diagram = _mounted_detail(mock_ui, "pr", 17)
    _assert_required_stage_visible(diagram, "local repair admission")
    rows = [row for call in mock_ui.table.call_args_list for row in call.kwargs.get("rows", [])]
    assert any("admission_status: superseded" in row.get("facts", "") and original.job_id in row["facts"] for row in rows)


@pytest.mark.parametrize("condition", ["unchanged", "incomplete", "unavailable", "running", "entered", "claim_race"])
def test_stale_retirement_preserves_uncertain_or_claimed_jobs(pending_repair, condition) -> None:
    engine, slots, owner, original = pending_repair
    store = engine.local_job_store
    changed = _pr(17)
    changed["base"]["sha"] = "B2"
    engine.github.get_pull_request_metadata_strict.side_effect = lambda *_: changed
    if condition == "unchanged":
        if original.kind is LocalJobKind.PR_CI_FAILURE:
            changed["base"]["sha"] = "B1"
    elif condition == "incomplete":
        changed["head"]["sha"] = ""
    elif condition == "unavailable":
        if original.kind is LocalJobKind.PR_MERGE_CONFLICT:
            engine.github.get_branch_tip_sha_strict.side_effect = OSError("branch ref unavailable")
        else:
            engine.github.get_pull_request_metadata_strict.side_effect = RuntimeError("offline")
    elif condition == "running":
        assert store.claim(original.job_id) is not None
        original = store.get(original.job_id)
    elif condition == "entered":
        original = replace(original, provider_entered=True)
    elif condition == "claim_race":
        assert store.claim(original.job_id) is not None
    assert engine._retire_superseded_pending_pr_repair("owner/repo", original, slots) is False
    assert store.get(original.job_id).state is not LocalJobState.SETTLED
    assert slots.active_execution_ids(owner) == (original.implementation_execution_id,)


def test_explicit_pending_reason_includes_preparation_failure(pending_repair) -> None:
    engine, _slots, _owner, original = pending_repair

    class Adapter:
        def authorize_provider_entry(self, job):
            raise RuntimeError("source unavailable")

    with _production_scope(engine), patch("auto_coder.pr_local_job_runtime.build_pr_local_job_adapters", return_value={original.kind: Adapter()}):
        result = engine.process_single("owner/repo", "pr", 17, explicit_only=True, force=True)
    assert result["errors"] == []
    assert "authorization unavailable: source unavailable" in result["target_reason"]
    assert engine.local_job_store.get(original.job_id).state is LocalJobState.PENDING


def _webhook(engine, data):
    from auto_coder.entity_invalidation import EntityIdentity

    queue = engine.invalidations
    assert queue.invalidate(EntityIdentity("owner/repo", "pr", 17))
    claim = queue.claim("owner/repo")
    assert claim is not None and queue.begin_processing(claim)
    return Candidate("pr", data, 0, invalidation_generation=claim.generation), claim


def _ordinary(engine, candidate):
    return engine._process_single_candidate("owner/repo", candidate, origin="durable-invalidation-worker")


@pytest.mark.parametrize("pending_repair", [("pr", RepairKind.CI_FAILURE), ("issue", RepairKind.CI_FAILURE)], indirect=True)
@pytest.mark.parametrize("winner", ["retirement", "entry", "refusal"])
@pytest.mark.asyncio
async def test_ordinary_webhook_races_workspace_entry(pending_repair, winner):
    import asyncio
    import threading

    from auto_coder.entity_invalidation import EntityIdentity
    from auto_coder.invocation_admission import InvocationAdmissionGate
    from auto_coder.local_job_runner import LocalJobProviderEntryRefused, LocalJobRunner
    from auto_coder.util.gh_cache import GitHubClient
    from tests.ci_observation_fakes import authoritative_ci_status

    engine, slots, owner, job = pending_repair
    jobs = engine.local_job_store
    lifetime = slots.owner_incarnation(owner)
    preparing, proceed, entered, finish = (threading.Event() for _ in range(4))
    checkpoints = []
    attempts = []
    retire = jobs.retire_ci_repair

    def race_retirement(snapshot, *args):
        if not attempts and winner != "retirement":
            proceed.set()
            if winner == "refusal":
                runner.close(wait=True)
                assert jobs.get(job.job_id) == expected
            else:
                assert entered.wait(5)
        changed = retire(snapshot, *args)
        attempts.append((snapshot.state, changed))
        return changed

    class Adapter:
        def authorize_provider_entry(self, record):
            return record.job_id == job.job_id

        def invoke_at_provider_entry(self, record, checkpoint):
            preparing.set()
            assert proceed.wait(10)
            if winner == "refusal":
                raise LocalJobProviderEntryRefused("target changed during preparation")
            checkpoints.append(checkpoint())
            if not checkpoints[-1]:
                raise LocalJobProviderEntryRefused("lost provider entry")
            entered.set()
            assert finish.wait(10)
            return LocalJobExecutionResult(InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")

    runner = LocalJobRunner(jobs, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters={job.kind: Adapter()})
    current = _pr(17)
    current["head"]["sha"] = "H2"
    engine.github.get_pull_request_metadata_strict.side_effect = lambda *_: current
    # The retained job belongs to H17. Both native reads for this synchronize
    # event must observe H2 before the worker may attempt retirement.
    install_pr_history(engine.github, "H2")
    del slots.resolve_owner
    if owner.kind == "issue":
        current["body"] = f"Closes #{owner.number}\n{current['body']}"
        engine.github.get_issue.return_value = {"number": owner.number, "state": "open"}
    del engine._create_candidate_from_single
    engine.github.get_pr_details.side_effect = lambda pr: GitHubClient.get_pr_details(engine.github, pr)
    traces = get_trace_collector()
    traces.clear()
    try:
        assert runner.poll() == 1 and preparing.wait(10)
        running = jobs.get(job.job_id)
        assert running.state is LocalJobState.RUNNING and not running.provider_entered
        expected = running
        if winner == "refusal":
            expected = replace(running, state=LocalJobState.PENDING, execution_incarnation="", runner_owner="", diagnostic="target changed during preparation")
        with (
            patch.object(jobs, "retire_ci_repair", side_effect=race_retirement),
            _production_scope(engine),
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True),
            patch("auto_coder.pr_processor.retry_pending_stale_review_thread_rollbacks", return_value=[]),
            patch("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"}),
            patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1])),
            patch("auto_coder.pr_processor._coordinate_pr_review", return_value=["H2 green"]) as process,
        ):
            assert engine.invalidations.invalidate(EntityIdentity("owner/repo", "pr", 17), "h2", "pull_request", "synchronize")
            await engine._enqueue_pending_invalidations("owner/repo")
            worker = asyncio.create_task(engine._worker_loop("owner/repo", 0, "pr"))
            try:
                await asyncio.wait_for(engine.queue.join(), 6)
            finally:
                engine.request_graceful_shutdown("test complete")
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            events = [event for event in traces.get_snapshot(repository="owner/repo", item_type="pr", item_number=17).events if (event.facts or {}).get("admission_status") == "superseded"]
            assert (
                attempts
                == {
                    "retirement": [(LocalJobState.RUNNING, True)],
                    "entry": [(LocalJobState.RUNNING, False)],
                    "refusal": [(LocalJobState.RUNNING, False), (LocalJobState.PENDING, True)],
                }[winner]
            )
            if winner == "entry":
                process.assert_not_called()
                assert events == []
                assert jobs.get(job.job_id).provider_entered
                assert slots.active_execution_ids(owner) == (job.implementation_execution_id,)
            else:
                assert len(events) == 1
                assert events[0].facts["job_id"] == job.job_id
                assert events[0].facts["provider_started"] is False
                assert events[0].facts["prior_state"] == expected.state.value
                with patch("auto_coder.dashboard.ui") as ui:
                    _assert_required_stage_visible(_mounted_detail(ui, "pr", 17), "local repair admission")
                    rows = [row for call in ui.table.call_args_list for row in call.kwargs.get("rows", [])]
                    assert any("admission_status: superseded" in row.get("facts", "") and job.job_id in row["facts"] and "current_head: H2" in row["facts"] for row in rows)
                process.assert_called_once()
                assert process.call_args.args[2]["head"]["sha"] == "H2"
                assert jobs.get(job.job_id) == replace(expected, state=LocalJobState.SETTLED)
                assert slots.active_execution_ids(owner) == ()
                assert jobs.pending_ci_release("owner/repo", 17) is None
                with jobs._operation_connection() as db:
                    receipt = db.execute("SELECT expected_state, runner_owner, execution_incarnation, owner_incarnation, execution_id FROM local_ci_retirements WHERE job_id=? AND released_at IS NOT NULL", (job.job_id,)).fetchone()
                    assert tuple(receipt) == (expected.state.value, expected.runner_owner, expected.execution_incarnation, lifetime, job.implementation_execution_id)
            assert slots.owner_incarnation(owner) == lifetime
            assert engine.invalidations.claim("owner/repo") is None
    finally:
        proceed.set()
        finish.set()
        runner.close(wait=True)
    assert checkpoints == ([] if winner == "refusal" else [winner == "entry"])
    if winner != "entry":
        from auto_coder.pr_repair_finalizer import PRRepairJobFinalizer, PRRepairPublicationDisposition

        effects = MagicMock(side_effect=AssertionError("superseded job must never publish or wake"))
        assert PRRepairJobFinalizer(jobs, effects, effects, finish_execution=effects).finalize(job.job_id).disposition is PRRepairPublicationDisposition.REFUSED
        effects.assert_not_called()
        assert not entered.is_set()
        assert jobs.get_execution_result_artifact(job.job_id, running.execution_incarnation) is None
        assert jobs.get(job.job_id) == replace(expected, state=LocalJobState.SETTLED)


@pytest.mark.parametrize("pending_repair", [("pr", RepairKind.CI_FAILURE)], indirect=True)
@pytest.mark.parametrize("condition", ["unknown", "entered", "owner", "replacement", "unavailable", "incomplete", "same", "newer", "different_candidate", "claim_changed", "runner_changed", "execution_changed", "result"])
def test_ordinary_ci_retirement_refusals(pending_repair, condition):
    from auto_coder.entity_invalidation import EntityIdentity

    engine, slots, owner, job = pending_repair
    jobs = engine.local_job_store
    running = jobs.claim(job.job_id, "" if condition == "unknown" else "runner")
    assert running.acquired
    assert jobs.record_runner_diagnostic(running, "workspace unavailable, stale head")
    current = _pr(17)
    if condition != "same":
        current["head"]["sha"] = "H2"
    candidate, delivery = _webhook(engine, current)

    def strict(*_):
        if condition == "unavailable":
            raise RuntimeError("offline")
        if condition == "newer":
            assert engine.invalidations.invalidate(EntityIdentity("owner/repo", "pr", 17))
        if condition == "incomplete":
            return {**current, "base": {"sha": "B1"}}
        if condition == "different_candidate":
            return {**current, "head": {**current["head"], "sha": "H3"}}
        if condition in ("runner_changed", "execution_changed", "claim_changed"):
            with jobs._connect() as db:
                if condition == "runner_changed":
                    db.execute("UPDATE local_jobs SET runner_owner='replacement' WHERE job_id=?", (job.job_id,))
                elif condition == "execution_changed":
                    db.execute("UPDATE local_jobs SET implementation_execution_id='replacement' WHERE job_id=?", (job.job_id,))
                else:
                    db.execute("UPDATE local_pr_repair_claims SET base_identity='B2' WHERE job_id=?", (job.job_id,))
        return current

    engine.github.get_pull_request_metadata_strict.side_effect = strict
    if condition == "owner":
        slots.resolve_owner.return_value = ImplementationOwner("issue", 20)
    if condition == "entered":
        assert jobs.mark_provider_entered(running)
    if condition == "replacement":
        slots.finish_execution(owner, job.implementation_execution_id)
        assert slots.start_execution(owner)
    if condition == "result":
        assert jobs.persist_result_artifact(running, InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")
    before = slots.storage_path.read_bytes()
    with _production_scope(engine), patch("auto_coder.automation_engine.process_pull_request") as process:
        result = _ordinary(engine, candidate)
    process.assert_not_called()
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert slots.storage_path.read_bytes() == before
    assert jobs.get(job.job_id).state is LocalJobState.RUNNING
    assert jobs.pending_ci_release("owner/repo", 17) is None
    if condition in ("runner_changed", "execution_changed"):
        assert not jobs.mark_provider_entered(running)
    assert engine.invalidations.complete(delivery) == (condition == "newer")


@pytest.mark.parametrize("pending_repair", [("pr", RepairKind.CI_FAILURE)], indirect=True)
@pytest.mark.parametrize("failure", ["slot", "ack", "replacement", "startup"])
def test_ordinary_ci_retirement_restart(pending_repair, failure):
    from auto_coder.automation_config import ProcessedPRResult

    engine, slots, owner, job = pending_repair
    jobs = engine.local_job_store
    lifetime = slots.owner_incarnation(owner)
    running = jobs.claim(job.job_id, "runner")
    assert running.acquired
    current = _pr(17)
    current["base"]["sha"] = "B2"
    engine.github.get_pull_request_metadata_strict.side_effect = lambda *_: current
    candidate, delivery = _webhook(engine, current)
    fault = patch.object(slots, "_write", side_effect=OSError("interrupted")) if failure in {"slot", "startup"} else patch.object(jobs, "confirm_ci_release", side_effect=OSError("interrupted"))
    with _production_scope(engine), fault, patch("auto_coder.automation_engine.process_pull_request") as process:
        result = _ordinary(engine, candidate)
    process.assert_not_called()
    assert result.error == "CI repair reconciliation unavailable"
    assert not jobs.mark_provider_entered(running)
    release = jobs.pending_ci_release("owner/repo", 17)
    assert (release["expected_state"], release["runner_owner"], release["execution_incarnation"], release["owner_incarnation"], release["execution_id"]) == (LocalJobState.RUNNING.value, "runner", running.record.execution_incarnation, lifetime, job.implementation_execution_id)
    assert slots.active_execution_ids(owner) == ((job.implementation_execution_id,) if failure in {"slot", "startup"} else ())
    successor = slots.start_execution(owner) if failure == "replacement" else None
    if failure == "replacement":
        assert successor and successor != job.implementation_execution_id
    restarted = AutomationEngine(engine.github, AutomationConfig())
    restarted.local_job_store = LocalJobStore()
    restored = restarted.implementation_slots = ImplementationSlotRepository("owner/repo", 3)
    restored.resolve_owner = MagicMock(return_value=owner)
    restarted.invalidations = engine.invalidations
    assert job.implementation_execution_id in jobs.retained_execution_ids("owner/repo")
    if failure == "startup":
        restarted._recover_ci_releases("owner/repo", restored)
        assert restored.active_execution_ids(owner) == ()
        assert jobs.pending_ci_release("owner/repo", 17) is None
    with _production_scope(restarted), patch("auto_coder.automation_engine.process_pull_request", return_value=ProcessedPRResult(current, ["current"])) as process:
        for _ in range(2):
            _ordinary(restarted, candidate)
        assert process.call_count == (0 if successor else 2)
    assert restored.active_execution_ids(owner) == ((successor,) if successor else ())
    assert restored.owner_incarnation(owner) == lifetime
    assert jobs.pending_ci_release("owner/repo", 17) is None
    assert job.implementation_execution_id not in jobs.retained_execution_ids("owner/repo")
    assert jobs.get(job.job_id) == replace(running.record, state=LocalJobState.SETTLED)
    with jobs._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM local_ci_retirements WHERE released_at IS NOT NULL").fetchone()[0] == 1
    assert not engine.invalidations.complete(delivery)


@pytest.mark.parametrize("pending_repair", [("pr", RepairKind.CI_FAILURE)], indirect=True)
@pytest.mark.parametrize("failure", ["enumeration", "lookup", "acknowledgement"])
@pytest.mark.asyncio
async def test_startup_retries_unavailable_ci_release_before_slot_reconciliation(pending_repair, failure, tmp_path, monkeypatch):
    import asyncio
    import sqlite3
    from unittest.mock import AsyncMock

    from auto_coder.automation_engine import STARTUP_RECONCILIATION_EFFECT, STARTUP_RECONCILIATION_STAGE, _StartupReconciliationHandler
    from auto_coder.github_pending_work import PendingWorkStore, WorkIdentity
    from auto_coder.local_job_handoff import LocalJobStoreUnavailable

    engine, slots, owner, job = pending_repair
    jobs = engine.local_job_store
    lifetime = slots.owner_incarnation(owner)
    other = ImplementationOwner("pr", 18)
    unrelated = slots.start_execution(other)
    assert unrelated
    # Crash boundary after durable retirement but before the slot write.
    assert jobs.retire_ci_repair(job, jobs.get_pr_repair_claim(job.job_id), owner.kind, owner.number, lifetime, "H2", "B1")
    before = slots.storage_path.read_bytes()
    pending = PendingWorkStore(tmp_path / "pending.sqlite3")
    identity = WorkIdentity(job.repository, "startup", STARTUP_RECONCILIATION_STAGE)
    monkeypatch.setattr("auto_coder.automation_engine.get_pending_work_store", lambda repo: pending)
    monkeypatch.setattr("auto_coder.automation_engine.recover_obligations_at_startup", MagicMock())
    monkeypatch.setattr(slots, "reconcile", MagicMock())
    monkeypatch.setattr(engine, "_resume_local_issue_publications", MagicMock())
    monkeypatch.setattr(engine, "_reconcile_open_github_entities", AsyncMock())
    monkeypatch.setattr(engine, "_reconcile_managed_families", AsyncMock())
    engine._loop = asyncio.get_running_loop()
    engine._startup_reconciliation_event = asyncio.Event()
    engine._shutdown_event = asyncio.Event()
    wake = asyncio.Event()
    monkeypatch.setattr(engine, "_wake_pending_work", wake.set)
    # Make only the selected journal operation fail in the isolated SQLite store.
    column = "pr_number" if failure == "enumeration" else "execution_id"
    with jobs._operation_connection() as db:
        if failure == "acknowledgement":
            db.execute("CREATE TRIGGER reject_ack BEFORE UPDATE OF released_at ON local_ci_retirements BEGIN SELECT RAISE(ABORT, 'unavailable'); END")
        else:
            db.execute(f"ALTER TABLE local_ci_retirements RENAME COLUMN {column} TO unavailable")
    startup = asyncio.create_task(engine._perform_startup_reconciliation(job.repository))
    try:
        await asyncio.wait_for(wake.wait(), 3)
        obligation = pending.get(identity)
        assert obligation is not None and obligation.unfinished_effects == (STARTUP_RECONCILIATION_EFFECT,)
        handler = _StartupReconciliationHandler(engine, job.repository)
        with pytest.raises(LocalJobStoreUnavailable) as unavailable:
            await asyncio.to_thread(handler.dispatch, obligation)
        assert isinstance(unavailable.value.__cause__, sqlite3.Error)
        assert not startup.done() and not engine._startup_reconciliation_event.is_set()
        slots.reconcile.assert_not_called()
        assert slots.active_execution_ids(other) == (unrelated,)
        if failure == "acknowledgement":
            assert slots.active_execution_ids(owner) == ()
            assert jobs.pending_ci_release(job.repository, job.target_number) is not None
        else:
            assert slots.storage_path.read_bytes() == before
        with jobs._operation_connection() as db:
            if failure == "acknowledgement":
                db.execute("DROP TRIGGER reject_ack")
            else:
                db.execute(f"ALTER TABLE local_ci_retirements RENAME COLUMN unavailable TO {column}")
        outcome = await asyncio.to_thread(handler.dispatch, obligation)
        assert outcome.completed_effects == (STARTUP_RECONCILIATION_EFFECT,)
        assert pending.complete_effect(identity, STARTUP_RECONCILIATION_EFFECT)
        await asyncio.wait_for(startup, 3)
    finally:
        engine._shutdown_event.set()
        await asyncio.wait_for(startup, 3)
    slots.reconcile.assert_called_once_with(engine.github, True)
    engine._reconcile_open_github_entities.assert_awaited_once_with(job.repository)
    assert jobs.pending_ci_release(job.repository, job.target_number) is None
    assert slots.active_execution_ids(owner) == ()
    assert slots.owner_incarnation(owner) == lifetime
    assert slots.active_execution_ids(other) == (unrelated,)


@pytest.mark.parametrize("pending_repair", [("pr", RepairKind.CI_FAILURE)], indirect=True)
def test_ordinary_pending_ci_retirement_prevents_late_claim(pending_repair):
    from auto_coder.automation_config import ProcessedPRResult

    engine, slots, owner, job = pending_repair
    jobs = engine.local_job_store
    lifetime = slots.owner_incarnation(owner)
    current = _pr(17)
    current["head"]["sha"] = "H2"
    engine.github.get_pull_request_metadata_strict.side_effect = lambda *_: current
    candidate, delivery = _webhook(engine, current)
    with _production_scope(engine), patch("auto_coder.automation_engine.process_pull_request", return_value=ProcessedPRResult(current, ["current"])) as process:
        assert _ordinary(engine, candidate).error is None
        process.assert_called_once()
    assert not jobs.claim(job.job_id, "late").acquired
    assert jobs.get(job.job_id) == replace(job, state=LocalJobState.SETTLED)
    assert slots.active_execution_ids(owner) == ()
    assert slots.owner_incarnation(owner) == lifetime
    assert not engine.invalidations.complete(delivery)
