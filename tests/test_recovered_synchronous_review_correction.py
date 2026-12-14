"""Recovered native publication through ordinary review and the durable runner.

Git, owner/adoption/recovery stores, routing, allowance, command parsing and
publication are real. Only native GitHub observations and CLI output are fixtures.
"""

import copy
import json
import os
import subprocess
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from auto_coder import pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.cloud_manager import CloudManager, CloudTaskBinding
from auto_coder.cloud_run import CloudRunRepository
from auto_coder.codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository
from auto_coder.durable_repair_allowance import RepairAllowanceLedger, RepairAllowanceUninitializedError
from auto_coder.execution_trace import get_trace_collector
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.issue_dispatch import CandidateHandoff
from auto_coder.issue_publication_recovery import recovery_evidence
from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.local_execution_boundary import get_current_local_execution_boundary
from auto_coder.local_job_handoff import LocalJobKind, LocalJobState, LocalJobStore
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.local_review_repair import LocalReviewRepairStore, local_review_repair_db_path
from auto_coder.managed_implementation_contract import ManagedContractUnavailable
from auto_coder.muse_background_observation import current_muse_job_observation
from auto_coder.pr_correction_job import PRCorrectionJobAdapter, build_captured_executor
from auto_coder.speculative_jules_lifecycle import configure_speculative_jules_lifecycle
from auto_coder.util.gh_cache import PullRequestRepairMetadata, PullRequestRoutingMetadata, ReviewThread, ReviewThreadComment
from auto_coder.utils import CommandExecutor
from tests import test_issue_job_finalizer as finalizer_support
from tests import test_issue_job_workspace as workspace_support
from tests import test_issue_publication_recovery as recovery_support
from tests import test_issue_publication_recovery_ingress as ingress_support
from tests.ci_observation_fakes import authoritative_ci_status
from tests.pr_automation_fakes import install_pr_history
from tests.test_codex_exec_cloud_client import DONE, START, THREAD, _message, _result
from tests.test_codex_exec_cloud_edits import _response
from tests.test_issue_job_workspace import git

recovery_case = recovery_support.recovery_case
publication_ingress = ingress_support.publication_ingress
pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")


@pytest.fixture(autouse=True)
def native_target_test_script(monkeypatch):
    original = finalizer_support.repository
    # Production admission records the resolved type separately from its alias.
    monkeypatch.setattr(workspace_support, "CandidateHandoff", lambda backend, provider: CandidateHandoff(backend, "codex-exec-cloud" if provider == "hosted" else provider))

    def repository(tmp_path):
        root, _ = original(tmp_path)
        (root / "scripts").mkdir()
        (root / "scripts" / "test.sh").write_text("#!/bin/bash\nset -eu\ntest -s value.txt\ntest -s baseline.txt\n")
        git(root, "add", "scripts/test.sh")
        git(root, "commit", "-m", "Fixture target test entry")
        return root, git(root, "rev-parse", "HEAD")

    monkeypatch.setattr(finalizer_support, "repository", repository)


@pytest.fixture
def recovered(publication_ingress, monkeypatch):
    fixture = publication_ingress
    source = fixture.store.get(fixture.case.record.job_id)
    assert fixture.store.record_effect(fixture.finalizer._claim(source), "push", "indeterminate", "Original publication outcome unknown")
    ingress_support.recover_via_cli(fixture)
    fixture.store = LocalJobStore()
    native = fixture.native
    native.pr["base"]["sha"] = fixture.case.request.expected_parent
    native.pr.update(mergeable=True, labels=[])
    native.get_pr_comments = lambda *_: []
    native.get_pr_comments_strict = lambda *_: []
    native.get_pr_reviews_strict = lambda *_: []
    fixture.thread = ReviewThread(id="review-thread", comments=[ReviewThreadComment(database_id=201, body="Correct the retained value regression", author_login="human-reviewer")])
    monkeypatch.setattr(type(native), "get_pr_review_threads_strict", lambda *_: [fixture.thread], raising=False)
    native.get_pull_request_routing_metadata_strict = lambda *_: PullRequestRoutingMetadata("https://api.github.com", "owner/repo", 91, native.pr["state"], native.pr["body"], native.pr["head"]["repo"]["full_name"], native.pr["head"]["ref"], native.pr["head"]["sha"])
    install_pr_history(native, lambda *_: native.pr["head"]["sha"])
    config = LLMBackendConfiguration.load_from_dict({"backends": {"codex-exec-cloud": {"environment_id": "asenvcfg_fixture", "model": "fixture-model", "timeout": 30}, "hosted": {"backend_type": "codex-exec-cloud", "environment_id": "asenvcfg_fixture", "model": "fixture-model", "timeout": 30}}})
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.cli_helpers.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.backend_manager.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.codex_exec_cloud_client.get_llm_config", lambda: config)
    monkeypatch.setenv("AUTOCODER_CODEX_CLI", "fixture-codex")

    def forbidden_legacy(*_args, **_kwargs):
        pytest.fail("Recovered correction entered a legacy provider or replayed the Issue")

    monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient.submit_task", forbidden_legacy)
    monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient.start_task", forbidden_legacy)
    monkeypatch.setattr("auto_coder.issue_processor._dispatch_issue_candidates", forbidden_legacy)
    monkeypatch.setattr(pr_processor, "_close_empty_pr", lambda *_: SimpleNamespace(closed=False))
    monkeypatch.setattr(pr_processor, "retry_pending_stale_review_thread_rollbacks", lambda *_a, **_k: [])
    monkeypatch.setattr(pr_processor, "check_github_actions_and_exit_if_in_progress", lambda **_: True)
    monkeypatch.setattr(pr_processor, "_get_mergeable_state", lambda *_: {"mergeable": True, "merge_state_status": "clean"})
    monkeypatch.setattr(pr_processor, "_check_github_actions_status", authoritative_ci_status(success=True, ids=[1]))
    fixture.config = AutomationConfig(repo_name="owner/repo")
    fixture.config.AUTO_MERGE = False
    fixture.config.review_without_merge_pr_url = "https://github.com/owner/repo/pull/91"
    monkeypatch.chdir(fixture.case.checkpoint.workspace)
    return fixture


def ordinary(fixture):
    collector = get_trace_collector()
    collector.clear()
    with collector.start_execution(repository="owner/repo", item_type="pr", item_number=91, origin="explicit-single-target"), patch.object(pr_processor, "LabelManager") as labels:
        labels.return_value.__enter__.return_value = True
        result = pr_processor.process_pull_request(fixture.native, fixture.config, "owner/repo", copy.deepcopy(fixture.native.pr))
    print("ORDINARY RESULT", result.actions_taken)
    fixture.events = collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=91).events
    return result


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud", "hosted"], indirect=True)
@pytest.mark.parametrize("result_kind", ["published", "unknown", "cannot_fix"])
def test_ordinary_recovery_runs_one_distinct_correction_and_publishes(recovered, monkeypatch, tmp_path, result_kind):
    fixture = recovered
    source = fixture.store.get(fixture.case.record.job_id)
    receipt = fixture.store.get_effect_strict(source.job_id, source.execution_incarnation, "operator_recovery")
    original_push = fixture.store.get_effect_strict(source.job_id, source.execution_incarnation, "push")
    assert original_push.state == "indeterminate"
    calls = []
    native_head = fixture.case.request.expected_head
    # Produce a valid native patch independently of the correction implementation.
    workspace = fixture.case.checkpoint.workspace
    (workspace / "value.txt").write_text("corrected by bounded review\n")
    patch_text = git(workspace, "diff", "--binary", native_head, "--", "value.txt") + "\n"
    git(workspace, "restore", "value.txt")
    native_command = os.environ.get("AUTO_CODER_TEST_NATIVE_CLOUD_COMMAND") == "1"
    answer = "CANNOT_FIX" if result_kind == "cannot_fix" else _response(native_head, patch_text)
    output = _result(THREAD, START) if result_kind == "unknown" else _result(THREAD, START, _message(answer), DONE)
    executable = "fixture-codex"
    if native_command:
        stream = tmp_path / "cloud.jsonl"
        stream.write_text(output.stdout)
        executable_path = tmp_path / "fixture-codex"
        executable_path.write_text(f'#!/bin/bash\nset -eu\ncat > /dev/null\ncat "{stream}"\n')
        executable_path.chmod(0o700)
        executable = str(executable_path)
        monkeypatch.setenv("AUTOCODER_CODEX_CLI", executable)

    original_command = CommandExecutor.run_command

    def command(command, *args, **kwargs):
        if command[0] != executable:
            return original_command(command, *args, **kwargs)
        assert command == [executable, "exec", "--cloud", "--json", "--env", "asenvcfg_fixture", "--model", "fixture-model", "-"]
        prompt = kwargs["stdin_text"]
        assert native_head in prompt and "Correct the retained value regression" in prompt
        calls.append(command)
        observation = current_muse_job_observation()
        assert observation is not None
        assert (observation.job.job_id, observation.job.kind, observation.job.target_number) == (job.job_id, LocalJobKind.PR_REVIEW_CORRECTION, 91)
        if native_command:
            return original_command(command, *args, **kwargs)
        kwargs["stdout_observer"](output.stdout.encode())
        # Controlled completion facts, as in the maintained Cloud continuation
        # fixtures. This does not certify host kernel process confinement.
        boundary = get_current_local_execution_boundary()
        assert boundary is not None
        boundary.record_direct_process_completion(boundary.binding.invocation_id)
        boundary.record_violation_observation(boundary.binding.invocation_id)
        return output

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(command))
    first = ordinary(fixture)
    assert any("durable job" in action for action in first.actions_taken)
    ordinary(fixture)
    jobs = [job for job in fixture.store.discover_unsettled() if job.kind is LocalJobKind.PR_REVIEW_CORRECTION]
    assert len(jobs) == 1
    job = jobs[0]
    assert job is not None and job.kind is LocalJobKind.PR_REVIEW_CORRECTION
    assert job.backend_name == source.backend_name
    request = PRCorrectionJobAdapter._request(job)
    assert request.recovered_origin.endswith(source.job_id)
    assert request.base_sha == fixture.case.request.expected_parent
    assert any(event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("route_disposition") == "RECOVERED_SYNCHRONOUS" for event in fixture.events)
    # A reopened store/runner consumes only the correction, never the Issue.
    store = LocalJobStore()
    adapter = PRCorrectionJobAdapter(fixture.native, build_captured_executor, store)
    runner = LocalJobRunner(store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, job_ids=frozenset({job.job_id}), adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter})
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)
    completed = store.get(job.job_id)
    assert completed.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING, completed
    with store._connect() as db:
        starts = db.execute("SELECT job_id, repository, target_number, execution_incarnation, requested_thread, status FROM codex_cloud_starts").fetchall()
    assert [tuple(row) for row in starts] == [(job.job_id, "owner/repo", 91, completed.execution_incarnation, "", "observed")]
    artifact = json.loads(store.get_result_artifact(completed.result_reference).output)
    assert store.get_effect_strict(source.job_id, source.execution_incarnation, "push") == original_push
    if result_kind != "published":
        assert artifact["phase"] == ("indeterminate" if result_kind == "unknown" else "terminal_failure") and artifact["published"] is False, artifact
        assert git(fixture.case.remote, "rev-parse", "issue-41") == native_head
        ordinary(fixture)
        restarted = LocalJobRunner(LocalJobStore(), InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters={LocalJobKind.PR_REVIEW_CORRECTION: PRCorrectionJobAdapter(fixture.native, build_captured_executor, LocalJobStore())})
        try:
            assert restarted.poll() == 0
        finally:
            restarted.close(wait=True)
        assert len(calls) == 1
        assert store.get(source.job_id) == source
        assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}
        return
    assert artifact["phase"] == "awaiting_validation", artifact
    assert artifact["published"] is True
    candidate = git(fixture.case.remote, "rev-parse", "issue-41")
    assert candidate not in (native_head, fixture.case.request.expected_result)
    assert git(fixture.case.remote, "rev-parse", f"{candidate}^") == native_head
    assert git(fixture.case.remote, "show", f"{candidate}:value.txt") == "corrected by bounded review"
    assert len(calls) == 1
    assert store.get(source.job_id) == source
    assert store.get_effect_strict(source.job_id, source.execution_incarnation, "operator_recovery") == receipt
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}
    assert CodexPrAttributionRepository("owner/repo").get(91).disposition is AttributionDisposition.UNRESOLVED
    assert "auto-coder:local" not in fixture.native.pr["body"]
    assert CloudManager("owner/repo").read_bindings_strict() == {}
    assert CloudRunRepository("owner/repo").list_all() == []
    # The completed allowance and retained result wait for independent review;
    # processing the unchanged observation cannot spend another correction.
    again = ordinary(fixture)
    assert not any("durable job" in action for action in again.actions_taken)
    assert len(calls) == 1


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud"], indirect=True)
@pytest.mark.parametrize("change", ["head", "base_sha", "base_ref", "foreign", "receipt", "adoption", "owner", "provider", "resolved"])
def test_recovered_authority_is_fresh_at_runner_entry(recovered, monkeypatch, change):
    fixture = recovered
    ordinary(fixture)
    (job,) = [job for job in fixture.store.discover_unsettled() if job.kind is LocalJobKind.PR_REVIEW_CORRECTION]
    adapter = PRCorrectionJobAdapter(fixture.native, lambda *_: pytest.fail("invalid authority built a provider"), fixture.store)
    if change == "head":
        fixture.native.pr["head"]["sha"] = "f" * 40
    elif change == "base_sha":
        fixture.native.pr["base"]["sha"] = "f" * 40
    elif change == "base_ref":
        fixture.native.pr["base"]["ref"] = "other"
    elif change == "foreign":
        fixture.native.pr["head"]["repo"]["full_name"] = "other/repo"
    elif change == "receipt":
        with fixture.store._connect() as db:
            db.execute("UPDATE local_job_effects SET state='pending' WHERE name='operator_recovery'")
    elif change == "adoption":
        fixture.native.admitted.issues[41]["id"] += 1
    elif change == "owner":
        from auto_coder.implementation_slots import ImplementationOwner

        fixture.slots.release(ImplementationOwner("issue", 41))
        assert fixture.slots.reserve_new(ImplementationOwner("issue", 41))
    elif change == "provider":
        from auto_coder.cloud_manager import CloudManager, CloudTaskBinding

        assert CloudManager("owner/repo").ensure_binding(91, CloudTaskBinding("jules", "true-provider-task"))
    else:
        fixture.thread.is_resolved = True
    try:
        assert adapter.authorize_provider_entry(job) is False
    except ManagedContractUnavailable:
        # The runner treats unavailable native authority as definitely unentered.
        assert change in {"adoption", "base_ref", "foreign"}
    assert fixture.store.get(job.job_id).provider_entered is False
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}


def test_other_synchronous_backend_keeps_original_no_association_deferral(recovered):
    result = ordinary(recovered)
    assert any("no provider-owned cloud task association was found" in action for action in result.actions_taken)
    assert recovered.store.discover_unsettled() == ()


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud"], indirect=True)
@pytest.mark.parametrize("change", ["head", "base", "foreign", "receipt", "body_only", "unreadable_result"])
def test_stale_or_unproved_recovery_never_admits_a_job(recovered, change):
    fixture = recovered
    supplied = copy.deepcopy(fixture.native.pr)
    if change == "head":
        supplied["head"]["sha"] = "f" * 40
    elif change == "base":
        supplied["base"]["sha"] = "f" * 40
    elif change == "foreign":
        supplied["head"]["repo"]["full_name"] = "other/repo"
    elif change in {"receipt", "body_only"}:
        with fixture.store._connect() as db:
            db.execute("DELETE FROM local_job_effects WHERE name='operator_recovery'")
        supplied["body"] = "Issue #41, task_e_observed, thread 11111111-1111-4111-8111-111111111111"
        if change == "body_only":
            supplied["_verified_non_jules_pr_origin"] = "operator-recovery:supplied"
    else:
        with fixture.store._connect() as db:
            db.execute("UPDATE local_job_results SET output='unreadable'")
    result = pr_processor._delegate_cloud_review_thread_repair("owner/repo", supplied, fixture.native, (fixture.thread,), fixture.config)
    assert not result.delivered and not result.deferred
    assert fixture.store.discover_unsettled() == ()
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud"], indirect=True)
def test_recovery_revocation_after_workspace_preparation_never_enters_provider(recovered, monkeypatch):
    fixture = recovered
    ordinary(fixture)
    (job,) = [job for job in fixture.store.discover_unsettled() if job.kind is LocalJobKind.PR_REVIEW_CORRECTION]
    original = subprocess.run
    revoked = []

    def prepare(command, **kwargs):
        result = original(command, **kwargs)
        if command[:3] == ["git", "worktree", "add"]:
            with fixture.store._connect() as db:
                db.execute("UPDATE local_job_effects SET state='pending' WHERE name='operator_recovery'")
            revoked.append(True)
        return result

    monkeypatch.setattr(subprocess, "run", prepare)
    adapter = PRCorrectionJobAdapter(fixture.native, build_captured_executor, fixture.store)
    runner = LocalJobRunner(fixture.store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, job_ids=frozenset({job.job_id}), adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter})
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)
    assert revoked == [True]
    retained = fixture.store.get(job.job_id)
    assert retained.state is LocalJobState.PENDING and retained.provider_entered is False
    assert git(fixture.case.remote, "rev-parse", "issue-41") == fixture.case.request.expected_head


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud"], indirect=True)
@pytest.mark.parametrize("revocation", ["receipt", "claim", "generation", "runner_owner"])
def test_recovery_revocation_during_backend_baseline_never_sends(recovered, monkeypatch, revocation):
    from auto_coder import backend_manager

    fixture = recovered
    ordinary(fixture)
    (job,) = [job for job in fixture.store.discover_unsettled() if job.kind is LocalJobKind.PR_REVIEW_CORRECTION]
    original_tests = backend_manager.run_implementation_workspace_tests
    revoked = []

    def baseline(*args):
        original_tests(*args)
        if revocation == "receipt":
            with fixture.store._connect() as db:
                db.execute("UPDATE local_job_effects SET state='pending' WHERE name='operator_recovery'")
        elif revocation == "claim":
            with LocalReviewRepairStore(local_review_repair_db_path("owner/repo"))._connect() as db:
                db.execute("UPDATE local_review_repair_attempts SET phase='indeterminate'")
        elif revocation == "generation":
            with RepairAllowanceLedger()._connect() as db:
                db.execute("UPDATE generations SET lifecycle_state='PENDING_REVALIDATION'")
        else:
            with fixture.store._connect() as db:
                db.execute("UPDATE local_jobs SET runner_owner='replacement-owner' WHERE job_id=?", (job.job_id,))
        revoked.append(True)

    original_command = CommandExecutor.run_command
    provider_commands = []

    def command(command, *args, **kwargs):
        if command[0] == "fixture-codex":
            provider_commands.append(command)
        assert command[0] != "fixture-codex", "Revoked authority reached the provider"
        return original_command(command, *args, **kwargs)

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(command))
    monkeypatch.setattr(backend_manager, "run_implementation_workspace_tests", baseline)
    adapter = PRCorrectionJobAdapter(fixture.native, build_captured_executor, fixture.store)
    runner = LocalJobRunner(fixture.store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, job_ids=frozenset({job.job_id}), adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter})
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)
    assert revoked == [True]
    assert provider_commands == []
    completed = fixture.store.get(job.job_id)
    artifact = json.loads(fixture.store.get_result_artifact(completed.result_reference).output)
    assert artifact["phase"] == "indeterminate" and artifact["published"] is False
    assert "authority" in artifact["reason"]
    assert git(fixture.case.remote, "rev-parse", "issue-41") == fixture.case.request.expected_head


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud"], indirect=True)
@pytest.mark.parametrize("proof", ["missing", "revoked", "stale", "unreadable", "between_reads", "association", "competing_owner"])
def test_fresh_ordinary_repair_cannot_fall_back_to_historical_source_issue(recovered, monkeypatch, proof):
    """Lose recovery proof after native ingress, before fresh ordinary routing."""
    from auto_coder import pr_correction_job
    from auto_coder.cloud_task_engine import CloudTaskEngine
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts

    fixture = recovered
    manager = CloudManager("owner/repo")
    fixture.native.get_authenticated_user_login = lambda: "fixture-controller"
    fixture.native.add_comment_to_pr = lambda *_args, **_kwargs: None
    fixture.native.get_pull_request_repair_metadata_strict = lambda *_: PullRequestRepairMetadata(head_ref=fixture.native.pr["head"]["ref"], head_sha=fixture.native.pr["head"]["sha"], base_ref=fixture.native.pr["base"]["ref"])
    assert manager.ensure_binding(41, CloudTaskBinding("claude-routine", "historical-source-task"))
    contract = ManagedImplementationContracts(fixture.native).resolve_pr("owner/repo", 91, require_managed=True)
    assert contract.adoption.issue_number == 41
    counts = Counter()

    class HistoricalProvider:
        def send_followup(self, *_args, **_kwargs):
            counts["transport"] += 1
            return True

    def provider(*_args, **_kwargs):
        counts["provider"] += 1
        return HistoricalProvider()

    monkeypatch.setattr(CloudTaskEngine, "get_client_for_provider", provider)
    # Demonstrate eligibility through the real resolver, not a mocked route.
    historical = pr_processor._resolve_cloud_task_origin_from_sources("owner/repo", fixture.native.pr, fixture.native)
    assert historical.origin is not None and historical.origin.task_id == "historical-source-task"
    assert counts == Counter(provider=1)
    counts.clear()
    source = fixture.store.get(fixture.case.record.job_id)
    original_effect = LocalJobStore.get_effect_strict
    original_offer = pr_correction_job.offer_pr_correction_job
    original_command = CommandExecutor.run_command
    ready = []
    recovery_reads = []

    def offer(*args, **kwargs):
        counts["offer"] += 1
        return original_offer(*args, **kwargs)

    def command(command, *args, **kwargs):
        if command[0] == "fixture-codex":
            counts["command"] += 1
            raise AssertionError("Invalid recovered authority reached the command boundary")
        return original_command(command, *args, **kwargs)

    def source_execution(*_args, **_kwargs):
        counts["source"] += 1
        raise AssertionError("Invalid recovered authority replayed its Issue")

    def read_effect(self, job, incarnation, name):
        if ready and name == "operator_recovery":
            if proof == "unreadable":
                raise OSError("Recovery proof unavailable at fresh ordinary routing")
            if proof == "between_reads":
                recovery_reads.append(name)
                if len(recovery_reads) > 1:
                    return None
        return original_effect(self, job, incarnation, name)

    ci = authoritative_ci_status(success=True, ids=[1])

    def passing_ci(*args, **kwargs):
        result = ci(*args, **kwargs)
        if not ready:
            receipt = original_effect(fixture.store, source.job_id, source.execution_incarnation, "operator_recovery")
            saved = json.loads(receipt.evidence)
            with fixture.store._connect() as db:
                if proof == "missing":
                    db.execute("DELETE FROM local_job_effects WHERE job_id=? AND name='operator_recovery'", (source.job_id,))
                elif proof == "revoked":
                    db.execute("UPDATE local_job_effects SET state='pending' WHERE job_id=? AND name='operator_recovery'", (source.job_id,))
                elif proof == "stale":
                    evidence = recovery_evidence(source, replace(fixture.case.request, expected_owner="obsolete-owner"), saved["operator"], saved["tree"])
                    db.execute("UPDATE local_job_effects SET evidence=? WHERE job_id=? AND name='operator_recovery'", (evidence, source.job_id))
                elif proof == "association":
                    db.execute("DELETE FROM local_job_effects WHERE job_id=? AND name='association'", (source.job_id,))
            if proof == "competing_owner":
                assert manager.ensure_binding(91, CloudTaskBinding("claude-routine", "competing-pr-owner"))
            ready.append(fixture.native.pr["head"]["sha"])
        return result

    monkeypatch.setattr(pr_processor, "_check_github_actions_status", passing_ci)
    monkeypatch.setattr(LocalJobStore, "get_effect_strict", read_effect)
    monkeypatch.setattr(pr_correction_job, "offer_pr_correction_job", offer)
    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(command))
    monkeypatch.setattr("auto_coder.issue_processor._dispatch_issue_candidates", source_execution)
    first = ordinary(fixture)
    assert ready == [fixture.case.request.expected_head]
    repair_events = [event for event in fixture.events if event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("effect") == "review-thread-repair"]
    assert len(repair_events) == 1, first.actions_taken
    assert repair_events[0].facts["head_sha"] == fixture.case.request.expected_head
    assert repair_events[0].facts["route_disposition"] == ("CONFLICT" if proof == "competing_owner" else "UNAVAILABLE"), (counts, first.actions_taken)
    assert repair_events[0].outcome == "failed"
    assert counts == Counter(), first.actions_taken
    with pytest.raises(RepairAllowanceUninitializedError):
        RepairAllowanceLedger().get_snapshot("https://api.github.com", "owner/repo", 91, require_retained_state=False)
    # A fresh store and lifecycle composition represent restart, without carrying
    # a selected route decision forward into either subsequent evaluation.
    for _ in range(2):
        fixture.store = LocalJobStore()
        configure_speculative_jules_lifecycle(None)
        ordinary(fixture)
        assert fixture.store.discover_unsettled() == ()
        assert counts == Counter()
    assert fixture.store.get(source.job_id) == source
    expected_bindings = {"41": CloudTaskBinding("claude-routine", "historical-source-task")}
    if proof == "competing_owner":
        expected_bindings["91"] = CloudTaskBinding("claude-routine", "competing-pr-owner")
    assert manager.read_bindings_strict() == expected_bindings


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud"], indirect=True)
@pytest.mark.parametrize("initial", ["recovered", "explicit-local"])
@pytest.mark.parametrize("fresh", ["recovered", "explicit-local"])
def test_ordinary_route_revalidation_cannot_switch_executable_disposition(recovered, monkeypatch, initial, fresh):
    """Inject independent native observations, never a successful route decision."""
    from auto_coder import local_review_repair, pr_correction_job

    fixture = recovered
    native_reader = fixture.native.get_pull_request_routing_metadata_strict
    recovery = native_reader("owner/repo", 91)
    declared_local = replace(recovery, body="<!-- auto-coder:local-llm -->")
    metadata = {"recovered": recovery, "explicit-local": declared_local}
    observations = [metadata[initial], metadata[fresh]]
    seen = []
    counts = Counter()
    selected_backends = []
    original_allowance = local_review_repair.admit_local_repair_allowance
    original_offer = pr_correction_job.offer_pr_correction_job

    def read(*_args):
        current = observations[min(len(seen), len(observations) - 1)]
        seen.append(current)
        return current

    def allowance(*args, **kwargs):
        counts["allowance"] += 1
        return original_allowance(*args, **kwargs)

    def offer(request, backend, **kwargs):
        counts["offer"] += 1
        selected_backends.append(backend)
        return original_offer(request, backend, **kwargs)

    def general_backend(*_args):
        counts["general_backend"] += 1
        return ["codex"]

    monkeypatch.setattr(fixture.native, "get_pull_request_routing_metadata_strict", read)
    monkeypatch.setattr(local_review_repair, "admit_local_repair_allowance", allowance)
    monkeypatch.setattr(pr_correction_job, "offer_pr_correction_job", offer)
    monkeypatch.setattr(local_review_repair, "select_local_review_repair_candidates", general_backend)
    result = ordinary(fixture)
    assert seen[:2] == [metadata[initial], metadata[fresh]]
    if initial != fresh:
        (repair,) = [event for event in fixture.events if event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("effect") == "review-thread-repair"]
        assert repair.facts["route_disposition"] == "CONFLICT", (counts, result.actions_taken)
        assert repair.outcome == "failed"
        assert counts == Counter()
        assert selected_backends == []
        assert fixture.store.discover_unsettled() == ()
        with pytest.raises(RepairAllowanceUninitializedError):
            RepairAllowanceLedger().get_snapshot("https://api.github.com", "owner/repo", 91, require_retained_state=False)
        # A new evaluation can select either lane when its fresh observations
        # agree; the failed authorization must not disable that lane globally.
        observations[:] = [metadata[fresh], metadata[fresh]]
        seen.clear()
        fixture.store = LocalJobStore()
        result = ordinary(fixture)
    assert any("durable job" in action for action in result.actions_taken)
    assert counts == Counter(allowance=1, offer=1, **({"general_backend": 1} if fresh == "explicit-local" else {}))
    expected_backend = "codex" if fresh == "explicit-local" else "codex-exec-cloud"
    assert selected_backends == [expected_backend]
    (job,) = [job for job in fixture.store.discover_unsettled() if job.kind is LocalJobKind.PR_REVIEW_CORRECTION]
    assert job.backend_name == expected_backend
    assert bool(PRCorrectionJobAdapter._request(job).recovered_origin) is (fresh == "recovered")
