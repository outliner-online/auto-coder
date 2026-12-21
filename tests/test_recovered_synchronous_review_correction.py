"""Recovered native publication through ordinary review and the durable runner.

Git, owner/adoption/recovery stores, routing, allowance, command parsing and
publication are real. Only native GitHub observations and CLI output are fixtures.
"""

import copy
import json
import multiprocessing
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
    return configure_ordinary_fixture(fixture, monkeypatch)


def configure_ordinary_fixture(fixture, monkeypatch):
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
    fixture.backends = config.backends
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.cli_helpers.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.backend_manager.get_llm_config", lambda **_: config)
    for backend in config.backends.values():
        backend.environment_repository = "owner/repo"
    monkeypatch.setattr("auto_coder.codex_exec_cloud_client.get_llm_config", lambda **_: config)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(fixture.case.remote))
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


def ordinary(fixture, *, local_repair_context=None):
    collector = get_trace_collector()
    collector.clear()
    with collector.start_execution(repository="owner/repo", item_type="pr", item_number=91, origin="explicit-single-target"), patch.object(pr_processor, "LabelManager") as labels:
        labels.return_value.__enter__.return_value = True
        result = pr_processor.process_pull_request(fixture.native, fixture.config, "owner/repo", copy.deepcopy(fixture.native.pr), local_repair_context=local_repair_context)
    fixture.events = collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=91).events
    return result


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud", "hosted"], indirect=True)
@pytest.mark.parametrize("result_kind", ["published", "unknown", "cannot_fix"])
def test_ordinary_recovery_runs_one_distinct_correction_and_publishes(repair_controller_identity, recovered, monkeypatch, tmp_path, result_kind):
    fixture = recovered
    source = fixture.store.get(fixture.case.record.job_id)
    receipt = fixture.store.get_effect_strict(source.job_id, source.execution_incarnation, "operator_recovery")
    original_push = fixture.store.get_effect_strict(source.job_id, source.execution_incarnation, "push")
    assert original_push.state == "indeterminate"
    calls = []
    native_head = fixture.case.request.expected_head
    native_command = os.environ.get("AUTO_CODER_TEST_NATIVE_CLOUD_COMMAND") == "1"
    answer = "CANNOT_FIX"
    if result_kind == "published":
        # Prepare the simulated service's child independently of the controller.
        remote = fixture.case.remote
        scratch = tmp_path / "delivery"
        git(tmp_path, "clone", "--branch", "issue-41", str(remote), str(scratch))
        (scratch / "value.txt").write_text("corrected by bounded review\n")
        git(scratch, "add", "value.txt")
        staged = git(scratch, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit-tree", git(scratch, "write-tree"), "-p", native_head, "-m", "review correction")
        git(remote, "fetch", str(scratch), staged)
        answer = f"PUSHED_COMMIT: {staged}\nACTION_SUMMARY: Corrected the retained value"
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
        assert "refs/heads/issue-41" in prompt and "<<<PATCH>>>" not in prompt
        ref = prompt.split("Reserved new ref: ")[1].splitlines()[0]
        assert ref.startswith("refs/heads/auto-coder/staging/")
        if result_kind == "published":
            git(remote, "update-ref", ref, staged, "0" * 40)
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
    assert job.cloud_edit_transport == "push"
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
    assert fixture.store.discover_unsettled_strict() == ()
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


@pytest.mark.parametrize(
    ("recovery_case", "proof"),
    [("codex-exec-cloud", proof) for proof in ("missing", "revoked", "stale", "unreadable", "between_reads", "association", "competing_owner")] + [("hosted", proof) for proof in ("remapped", "unconfigured", "disabled", "missing_job", "unreadable_job")],
    indirect=["recovery_case"],
)
def test_fresh_ordinary_repair_cannot_fall_back_to_historical_source_issue(recovered, monkeypatch, proof):
    """Lose recovery proof after native ingress, before fresh ordinary routing."""
    from auto_coder import pr_correction_job
    from auto_coder.cloud_task_engine import CloudTaskEngine
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts

    fixture = recovered
    manager = CloudManager("owner/repo")
    fixture.native.get_authenticated_user_login = lambda: "fixture-controller"
    fixture.native.add_comment_to_pr = lambda *_args, **_kwargs: counts.update(["comment"])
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
    original_resolver = pr_processor._resolve_cloud_task_origin_from_sources

    def resolve(*args, **kwargs):
        counts["resolver"] += 1
        return original_resolver(*args, **kwargs)

    monkeypatch.setattr(pr_processor, "_resolve_cloud_task_origin_from_sources", resolve)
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
                elif proof == "missing_job":
                    db.execute("DELETE FROM local_jobs WHERE job_id=?", (source.job_id,))
                elif proof == "unreadable_job":
                    db.execute("UPDATE local_jobs SET invocation_outcome='invalid' WHERE job_id=?", (source.job_id,))
            if proof == "remapped":
                fixture.backends["hosted"].backend_type = "codex"
            elif proof == "disabled":
                fixture.backends["hosted"].enabled = False
            elif proof == "unconfigured":
                del fixture.backends["hosted"]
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
        assert fixture.store.discover_unsettled_strict() == ()
        assert counts == Counter()
    if proof in {"missing_job", "unreadable_job"}:
        assert fixture.store.get(source.job_id) is None
        assert original_effect(fixture.store, source.job_id, source.execution_incarnation, "operator_recovery").state == "completed"
    else:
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
        assert fixture.store.discover_unsettled_strict() == ()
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


def lose_fixture_store(fixture, tmp_path, storage):
    from auto_coder.local_job_handoff import default_local_job_db_path

    path = default_local_job_db_path()
    assert path == fixture.store.path and path.resolve().parent.parent.name.startswith("ac_test_home_")
    for file in path.parent.glob(path.name + "*"):
        file.rename(tmp_path / ("retained-" + file.name))
    assert not path.exists()
    if storage == "empty":
        assert LocalJobStore().get(fixture.case.record.job_id) is None
    elif storage == "unreadable":
        path.write_bytes(b"invalid fixture database")
    configure_speculative_jules_lifecycle(None)


def _restart_ordinary_worker(pair, pr, case, storage, reviewer):
    """Open persisted controller state in a new interpreter with no ingress cache."""
    from tests.issue_execution_support import AdmittedIssueNative

    native = ingress_support.IngressNative(AdmittedIssueNative(pair, 41), pr)
    native.get_authenticated_user_login = lambda: "fixture-controller"
    native.get_pull_request_repair_metadata_strict = lambda *_: PullRequestRepairMetadata(head_ref=pr["head"]["ref"], head_sha=pr["head"]["sha"], base_ref=pr["base"]["ref"])
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda *_: reviewer)
        fixture = configure_ordinary_fixture(SimpleNamespace(native=native, case=case), monkeypatch)
        _assert_no_issue_delegation(fixture, storage)


@pytest.mark.parametrize("recovery_case", ["hosted"], indirect=True)
@pytest.mark.parametrize("storage", ["absent", "empty", "unreadable"])
def test_restart_without_local_job_store_never_delegates_to_issue(recovered, tmp_path, storage):
    from auto_coder.issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts

    fixture = recovered
    source = fixture.store.get(fixture.case.record.job_id)
    client = fixture.native
    client.get_authenticated_user_login = lambda: "fixture-controller"
    client.get_pull_request_repair_metadata_strict = lambda *_: PullRequestRepairMetadata(head_ref=client.pr["head"]["ref"], head_sha=client.pr["head"]["sha"], base_ref=client.pr["base"]["ref"])
    manager = CloudManager("owner/repo")
    client.pr["body"] = "Closes #41\nhttps://claude.ai/code/session_historical"
    historical = CloudTaskBinding("claude-routine", "session_historical")
    assert manager.ensure_binding(41, historical)
    lose_fixture_store(fixture, tmp_path, storage)
    contract = ManagedImplementationContracts(client).resolve_pr("owner/repo", 91, require_managed=True)
    assert contract.adoption.issue_number == 41 and contract.binding.publication_attempt == source.job_id
    identity = IssueAttemptIdentity("owner", "repo", 41, source.upstream_attempt)
    admission = IssueDispatchGuard().inspect(identity, import_legacy=False)
    assert (admission.provider, admission.claim_incarnation) == ("codex-exec-cloud", source.upstream_incarnation)
    case = SimpleNamespace(request=fixture.case.request, checkpoint=fixture.case.checkpoint, remote=fixture.case.remote)
    worker = multiprocessing.get_context("spawn").Process(target=_restart_ordinary_worker, args=(client.admitted.pair, client.pr, case, storage, pr_processor.resolve_reviewer_app_identity("owner/repo")))
    worker.start()
    worker.join(15)
    if worker.is_alive():
        worker.terminate()
        worker.join()
        pytest.fail("Restarted ordinary worker did not finish")
    assert worker.exitcode == 0
    _assert_no_issue_delegation(fixture, storage)
    assert manager.read_bindings_strict() == {"41": historical}
    assert IssueDispatchGuard().inspect(identity, import_legacy=False) == admission
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}
    with pytest.raises(RepairAllowanceUninitializedError):
        RepairAllowanceLedger().get_snapshot("https://api.github.com", "owner/repo", 91, require_retained_state=False)


def _assert_no_issue_delegation(fixture, storage):
    from auto_coder import pr_correction_job

    client = fixture.native
    with (
        patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider") as provider,
        patch.object(pr_correction_job, "offer_pr_correction_job", wraps=pr_correction_job.offer_pr_correction_job) as offer,
        patch.object(client, "add_comment_to_pr", create=True) as comment,
    ):
        provider.return_value.send_followup.return_value = True
        # Show that the live contract alone would still select the old Issue task.
        origin = pr_processor._resolve_cloud_task_origin_from_sources("owner/repo", client.pr, client).origin
        assert origin is not None and origin.task_id == "session_historical"
        provider.reset_mock()
        with patch.object(pr_processor, "_resolve_cloud_task_origin_from_sources", wraps=pr_processor._resolve_cloud_task_origin_from_sources) as resolver:
            configure_speculative_jules_lifecycle(None)
            result = ordinary(fixture)
            assert (resolver.call_count, provider.call_count, provider.return_value.send_followup.call_count, offer.call_count, comment.call_count) == (0, 0, 0, 0, 0), result.actions_taken
            if storage == "unreadable":
                assert any("Manual publication provenance unavailable" in action for action in result.actions_taken), result.actions_taken
            else:
                assert any(event.stage_id == "pr.repair-delegation" and event.facts.get("route_disposition") == "UNAVAILABLE" and event.outcome == "failed" for event in fixture.events), result.actions_taken


@pytest.fixture
def provider_publication(publication_ingress, monkeypatch):
    from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose

    # A local job for the same Issue exists but never acquired this product role.
    fixture = configure_ordinary_fixture(publication_ingress, monkeypatch)
    source = fixture.store.get(fixture.case.record.job_id)
    client = fixture.native
    pr = client.pr
    pr["base"]["sha"] = fixture.case.request.expected_parent
    head = pr["head"]
    ledger = WorkflowPrBindingRepository("owner/repo")
    target = dict(target_branch=pr["base"]["ref"], head_repository="owner/repo", head_ref=head["ref"])
    role = ledger.reserve(**target, purpose=WorkflowPrPurpose.IMPLEMENTATION, members=(41,), publication_attempt="claude-routine:adoption:incarnation:attempt", specification_repository=source.specification_repository, specification_branch=source.specification_branch)
    assert role.disposition is WorkflowBindingDisposition.RESERVED
    assert ledger.confirm(role.binding.binding_id, 91, repository="owner/repo", **target).disposition is WorkflowBindingDisposition.CONFIRMED
    assert fixture.store.get(role.binding.publication_attempt) is None
    client.get_authenticated_user_login = lambda: "fixture-controller"
    client.add_comment_to_pr = lambda *_args, **_kwargs: None
    client.get_pr_comments = client.get_pr_comments_strict = lambda *_: []
    client.get_pull_request_repair_metadata_strict = lambda *_: PullRequestRepairMetadata(head_ref=head["ref"], head_sha=head["sha"], base_ref=pr["base"]["ref"])
    return fixture


@pytest.mark.parametrize("storage", ["present", "absent", "empty", "unreadable"])
def test_independent_provider_publication_without_local_job_keeps_direct_task(provider_publication, tmp_path, storage):
    fixture = provider_publication
    source = fixture.store.get(fixture.case.record.job_id)
    pr = fixture.native.pr
    manager = CloudManager("owner/repo")
    assert manager.ensure_binding(91, CloudTaskBinding("claude-routine", "independent-pr-task"))
    pr["body"] = "Closes #41\nhttps://claude.ai/code/session_historical"
    assert manager.ensure_binding(41, CloudTaskBinding("claude-routine", "session_historical"))
    if storage != "present":
        lose_fixture_store(fixture, tmp_path, storage)
    with patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider") as provider:
        send = provider.return_value.send_followup
        send.return_value = True
        result = ordinary(fixture)
        assert send.call_count == 1, result.actions_taken
        assert send.call_args.args[0] == "independent-pr-task"
    if storage == "present":
        assert fixture.store.get(source.job_id) == source


@pytest.mark.parametrize("recovery_case", ["hosted"], indirect=True)
def test_recovered_alias_change_after_offer_denies_runner_entry(recovered):
    ordinary(recovered)
    (job,) = recovered.store.discover_unsettled_strict()
    assert (job.kind, job.backend_name) == (LocalJobKind.PR_REVIEW_CORRECTION, "hosted")
    recovered.backends["hosted"].backend_type = "codex"
    adapter = PRCorrectionJobAdapter(recovered.native, lambda *_: pytest.fail("remapped alias built a provider"), recovered.store)
    assert adapter.authorize_provider_entry(job) is False
    assert recovered.store.get(job.job_id).provider_entered is False


@pytest.mark.parametrize("recovery_case", ["hosted"], indirect=True)
@pytest.mark.parametrize("fault", ["unavailable", "conflict", "not_found", "changed_role"])
def test_transient_role_read_cannot_dispatch_historical_issue(recovered, tmp_path, monkeypatch, fault):
    from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowBindingResult, WorkflowPrBindingRepository

    fixture = recovered
    client = fixture.native
    client.pr["body"] = "Closes #41\nhttps://claude.ai/code/session_historical"
    client.get_authenticated_user_login = lambda: "fixture-controller"
    client.get_pull_request_repair_metadata_strict = lambda *_: PullRequestRepairMetadata(head_ref=client.pr["head"]["ref"], head_sha=client.pr["head"]["sha"], base_ref=client.pr["base"]["ref"])
    assert CloudManager("owner/repo").ensure_binding(41, CloudTaskBinding("claude-routine", "session_historical"))
    lose_fixture_store(fixture, tmp_path, "absent")
    ledger = WorkflowPrBindingRepository("owner/repo")
    original = ledger.get_by_pr(91)
    assert original.binding.publication_attempt == fixture.case.record.job_id
    read = WorkflowPrBindingRepository.get_by_pr
    metadata = client.get_pull_request_routing_metadata_strict
    observations = []

    def observe(*args):
        observations.append(fault)
        monkeypatch.setattr(client, "get_pull_request_routing_metadata_strict", metadata)
        monkeypatch.setattr(WorkflowPrBindingRepository, "get_by_pr", transient)
        return metadata(*args)

    def transient(self, number):
        assert number == 91
        monkeypatch.setattr(WorkflowPrBindingRepository, "get_by_pr", read)
        observations.append(number)
        if fault == "changed_role":
            return replace(original, binding=replace(original.binding, publication_attempt="claude-routine:previous:incarnation:attempt"))
        return WorkflowBindingResult(WorkflowBindingDisposition(fault))

    monkeypatch.setattr(client, "get_pull_request_routing_metadata_strict", observe)
    with (
        patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider") as provider,
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as offer,
        patch.object(client, "add_comment_to_pr", create=True) as comment,
    ):
        provider.return_value.send_followup.return_value = True
        result = ordinary(fixture)
        assert observations == [fault, 91]
        assert ledger.get_by_pr(91) == original
        assert (provider.call_count, provider.return_value.send_followup.call_count, offer.call_count, comment.call_count) == (0, 0, 0, 0), result.actions_taken
        if fault == "changed_role":
            assert any("product ownership changed" in action for action in result.actions_taken)
        elif fault == "not_found":
            assert any("no provider-owned cloud task association" in action for action in result.actions_taken)
        else:
            assert any(event.stage_id == "pr.repair-delegation" and event.facts.get("route_disposition") == fault.upper() for event in fixture.events)
        ordinary(fixture)
        provider.assert_not_called()
        offer.assert_not_called()
        comment.assert_not_called()


@pytest.mark.parametrize("change", ["stable", "role", "task", "unavailable"])
def test_source_role_must_survive_until_assignment(provider_publication, monkeypatch, change):
    from auto_coder.claude_routine_client import ClaudeRoutineClient
    from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowBindingResult, WorkflowPrBindingRepository

    fixture = provider_publication
    fixture.native.pr["body"] = "Closes #41\nhttps://claude.ai/code/session_native"
    manager = CloudManager("owner/repo")
    assert manager.ensure_binding(41, CloudTaskBinding("claude-routine", "session_native"))
    role = WorkflowPrBindingRepository("owner/repo").get_by_pr(91)
    checks = []
    sends = []

    def assign(task, message, *, final_authority_check=None):
        if change == "role":
            changed = replace(role, binding=replace(role.binding, publication_attempt=fixture.case.record.job_id))
            monkeypatch.setattr(WorkflowPrBindingRepository, "get_by_pr", lambda *_: changed)
        elif change == "unavailable":
            monkeypatch.setattr(WorkflowPrBindingRepository, "get_by_pr", lambda *_: WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE))
        elif change == "task":
            assert manager._write_bindings({"41": CloudTaskBinding("claude-routine", "session_changed")})
        checks.append(task)
        if final_authority_check is not None and not final_authority_check():
            return False
        sends.append(task)
        return True

    client = object.__new__(ClaudeRoutineClient)
    monkeypatch.setattr(ClaudeRoutineClient, "followup_quota_context", lambda *_: ("claude-routine", "offline"))
    monkeypatch.setattr(client, "send_followup", assign)
    with patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=client):
        result = ordinary(fixture)
    assert checks == ["session_native"], result.actions_taken
    assert sends == (["session_native"] if change == "stable" else []), result.actions_taken
    assert any("Requested Claude Routine task" in action for action in result.actions_taken) == (change == "stable")


def validation_assignment(fixture, monkeypatch, before_assignment=lambda: None, *, resolved=False):
    from auto_coder import claude_routine_client as claude

    native = fixture.native
    native.get_authenticated_user_login = lambda: "fixture-controller"
    native.get_pull_request_repair_metadata_strict = lambda *_: PullRequestRepairMetadata(head_ref=native.pr["head"]["ref"], head_sha=native.pr["head"]["sha"], base_ref=native.pr["base"]["ref"])
    body = "### Auto-Coder adversarial finding\nCorrect the retained value regression"
    fixture.thread.comments[0] = ReviewThreadComment(database_id=201, body=body, author_login="fixture-controller")
    if resolved:
        fixture.thread = replace(fixture.thread, is_resolved=True)
    client = object.__new__(claude.ClaudeRoutineClient)
    monkeypatch.setattr(client, "get_task", lambda *_: None)
    client.repo_name = "owner/repo"
    client.backend_name = "claude-routine"
    client.oauth_token = client.token = "fixture"
    client.active_sessions = {}
    client.usage_markers = []
    monkeypatch.setattr(claude, "resolve_claude_oauth_token_non_inference", lambda *_: "fixture")
    checks = []

    def usage(*args, **kwargs):
        checks.append("quota")
        before_assignment()
        return SimpleNamespace(available=True, insufficient=False)

    monkeypatch.setattr(claude, "observe_claude_usage_strict", usage)
    with (
        patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider", return_value=client) as provider,
        patch.object(claude.CommandExecutor, "run_command", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as command,
        patch.object(native, "add_comment_to_pr", create=True) as comment,
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as offer,
    ):
        result = pr_processor._send_adversarial_validation_feedback_to_cloud_task("owner/repo", native.pr, native.pr["head"]["sha"], "NEEDS_FIX", native, (body,), fixture.config, resolved_root_authority=(lambda: (201,)) if resolved else None)
        offer.assert_not_called()
        return result, checks, [call.args[0][2] for call in command.call_args_list], provider.call_count, comment.call_count


@pytest.mark.parametrize("recovery_case", ["hosted"], indirect=True)
@pytest.mark.parametrize("fault", ["not_found", "changed_role"])
def test_validation_cannot_regain_historical_issue_after_transient_role(recovered, tmp_path, monkeypatch, fault):
    from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowBindingResult, WorkflowPrBindingRepository

    recovered.native.pr["body"] = "Closes #41\nhttps://claude.ai/code/session_historical"
    assert CloudManager("owner/repo").ensure_binding(41, CloudTaskBinding("claude-routine", "session_historical"))
    lose_fixture_store(recovered, tmp_path, "absent")
    ledger = WorkflowPrBindingRepository("owner/repo")
    role = ledger.get_by_pr(91)
    assert role.binding.publication_attempt == recovered.case.record.job_id
    read = WorkflowPrBindingRepository.get_by_pr

    def first(self, number):
        assert number == 91
        monkeypatch.setattr(WorkflowPrBindingRepository, "get_by_pr", read)
        if fault == "not_found":
            return WorkflowBindingResult(WorkflowBindingDisposition.NOT_FOUND)
        return replace(role, binding=replace(role.binding, publication_attempt="claude-routine:previous:incarnation:attempt"))

    monkeypatch.setattr(WorkflowPrBindingRepository, "get_by_pr", first)
    result, checks, commands, providers, comments = validation_assignment(recovered, monkeypatch)
    assert WorkflowPrBindingRepository.get_by_pr is read
    assert ledger.get_by_pr(91) == role
    assert (commands, checks, providers, comments) == ([], [], 0, 0), result
    assert not result.delivered


@pytest.mark.parametrize("owner", ["source", "direct", "late_local"])
def test_validation_transport_rechecks_source_at_assignment(provider_publication, monkeypatch, owner):
    from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository

    fixture = provider_publication
    manager = CloudManager("owner/repo")
    fixture.native.pr["body"] = "Closes #41\nhttps://claude.ai/code/session_native"
    assert manager.ensure_binding(41, CloudTaskBinding("claude-routine", "session_native"))
    if owner == "direct":
        assert manager.ensure_binding(91, CloudTaskBinding("claude-routine", "session_direct"))

    def drift():
        if owner == "late_local":
            role = WorkflowPrBindingRepository("owner/repo").get_by_pr(91)
            changed = replace(role, binding=replace(role.binding, publication_attempt=fixture.case.record.job_id))
            monkeypatch.setattr(WorkflowPrBindingRepository, "get_by_pr", lambda *_: changed)

    result, checks, commands, _, comments = validation_assignment(fixture, monkeypatch, drift)
    assert checks == ["quota"], result
    expected = {"direct": ["--cloud=session_direct"], "source": ["--cloud=session_native"], "late_local": []}
    assert commands == expected[owner], result
    assert result.delivered == (owner != "late_local")
    if owner == "late_local":
        assert comments == 0
        assert result.deferred
        assert not pr_processor._load_pending_review_feedback(pr_processor._cloud_review_repair_state_path("owner/repo"))


@pytest.mark.parametrize("change", ["stable", "source_projection"])
def test_validation_resolved_root_cannot_replace_direct_pr_with_same_issue_task(provider_publication, monkeypatch, change):
    fixture = provider_publication
    manager = CloudManager("owner/repo")
    binding = CloudTaskBinding("claude-routine", "session_shared")
    fixture.native.pr["body"] = "Closes #41\nhttps://claude.ai/code/session_shared"
    assert manager.ensure_binding(41, binding)
    assert manager.ensure_binding(91, binding)

    def drift():
        if change == "source_projection":
            assert manager._write_bindings({"41": binding})

    result, checks, commands, _, comments = validation_assignment(fixture, monkeypatch, drift, resolved=True)
    assert checks == ["quota"], result
    assert commands == (["--cloud=session_shared"] if change == "stable" else []), result
    assert result.delivered == (change == "stable")
    if change == "source_projection":
        assert result.diagnostic_reason == "resolved_root_authority_not_sent"
        assert comments == 0


@pytest.mark.parametrize("recovery_case", ["hosted"], indirect=True)
def test_upheld_review_cannot_delegate_recovered_pr_to_historical_issue(recovered, tmp_path, monkeypatch):
    from auto_coder.review_adjudication_orchestrator import AdjudicationEffectPlan, UpholdEffect

    native = recovered.native
    native.pr["body"] = "Closes #41\nhttps://claude.ai/code/session_historical"
    native.get_pull_request_repair_metadata_strict = lambda *_: PullRequestRepairMetadata(head_ref=native.pr["head"]["ref"], head_sha=native.pr["head"]["sha"], base_ref=native.pr["base"]["ref"])
    assert CloudManager("owner/repo").ensure_binding(41, CloudTaskBinding("claude-routine", "session_historical"))
    lose_fixture_store(recovered, tmp_path, "absent")
    effect = UpholdEffect("context", recovered.thread.id, 201, "decision", native.pr["head"]["sha"], "digest", "Preserve the retained value", recovered.thread.comments[0].body)
    monkeypatch.setattr(pr_processor, "_current_adjudication_ledger_snapshots", lambda *_: (object(),))
    monkeypatch.setattr(pr_processor, "plan_adjudication_effects", lambda *_: AdjudicationEffectPlan(upholds=(effect,)))
    with patch("auto_coder.cloud_task_engine.CloudTaskEngine.get_client_for_provider") as provider:
        provider.return_value.send_followup.return_value = True
        actions, revalidate = pr_processor._apply_review_adjudication_effects("owner/repo", 91, native.pr, native)
        assert (provider.call_count, provider.return_value.send_followup.call_count) == (0, 0), actions
        assert revalidate and any("was not delivered" in action for action in actions)


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud"], indirect=True)
def test_recovered_correction_provider_entry_read_order(recovered, monkeypatch):
    ordinary(recovered)
    (job,) = recovered.store.discover_unsettled_strict()
    native = recovered.native
    reads = []

    def count(name):
        reader = getattr(native, name)

        def observe(*args, **kwargs):
            reads.append(name)
            return reader(*args, **kwargs)

        monkeypatch.setattr(native, name, observe)

    history = "get_pr_automation_history_strict"
    routing = "get_pull_request_routing_metadata_strict"
    metadata = "get_pull_request_metadata_strict"
    threads = "get_pr_review_threads_strict"
    for name in (history, routing, metadata, threads):
        count(name)
    adapter = PRCorrectionJobAdapter(native, lambda *_: lambda *_: "", recovered.store)
    assert adapter.authorize_provider_entry(job) is True
    # Retain the managed contract read and both independent recovery proofs.
    proof = [routing, metadata, metadata]
    assert reads == [metadata, history, routing, *proof, *proof, threads]


@pytest.mark.parametrize("recovery_case", ["codex-exec-cloud"], indirect=True)
def test_external_recovered_verification(recovered, monkeypatch, tmp_path):
    """Observed workspace owner, continued publication, native CI and independent settlement."""
    from auto_coder import external_correction as external
    from auto_coder.canonical_pr_blocker_ledger import BlockerAdmissionPayload, BlockerAlias, CanonicalPRBlockerLedger
    from auto_coder.local_job_handoff import InvocationOutcome
    from tests.test_external_correction import command
    from tests.test_local_review_validation import _disposition

    f = recovered
    native = f.native
    native.pr["merged"] = False
    native.token = "fixture"
    root = f.thread.comments[0]
    marker = "<!-- auto-coder-two-tier-finding:v1:" + "a" * 64 + ":" + "b" * 64 + " -->\n"
    f.thread.comments[0] = replace(root, body=marker + "Original unresolved finding", author_login="fixture-reviewer[bot]")
    ns = (external.ORIGIN, "owner/repo", 91)
    blockers = CanonicalPRBlockerLedger()
    snapshot = blockers.initialize_namespace(*ns)
    blockers.admit_blocker(*ns, "strong", snapshot.ledger_revision, BlockerAdmissionPayload(category="IMPLEMENTATION", aliases=(BlockerAlias("strong_audit_finding", "round:original"), BlockerAlias("github_root_comment", "201"))))
    first = ordinary(f)
    pending = f.store.discover_unsettled_strict()
    assert len(pending) == 1, first.actions_taken
    job = pending[0]
    request = PRCorrectionJobAdapter._request(job)
    assert request.recovered_origin == "operator-recovery:" + f.case.record.job_id
    claim = f.store.claim(job.job_id)
    # Run production entry and workspace binding with a fixed offline response.
    adapter = PRCorrectionJobAdapter(native, lambda *_: lambda *_args: "CANNOT_FIX", f.store)
    assert adapter.authorize_provider_entry(claim.record)
    result = adapter.invoke(claim.record)
    assert result.outcome == InvocationOutcome.CANNOT_FIX, result.diagnostic
    artifact = f.store.persist_result_artifact(claim, result.outcome, result.output)
    assert f.store.record_result(claim, result.outcome, artifact.artifact_id)
    assert f.store.mark_downstream_pending(claim)
    assert f.store.settle(claim)
    retained = f.store.get(job.job_id)
    store = LocalReviewRepairStore(local_review_repair_db_path("owner/repo"))
    repair = store.get(request)
    assert retained.owner_incarnation == retained.upstream_incarnation == f"{repair.incarnation}:{job.owner_generation}"
    workspace = f.case.checkpoint.workspace

    def child(parent, tree):
        return git(workspace, "commit-tree", git(workspace, "rev-parse", tree + "^{tree}"), "-p", parent, "-m", "fixture child")

    head = child(request.head_sha, request.base_sha)
    native.pr["head"]["sha"] = head
    native.pr["base"]["sha"] = child(request.base_sha, request.base_sha)
    monkeypatch.setattr(external, "get_origin_push_url", lambda _: "https://github.com/owner/repo.git")
    monkeypatch.setattr(external, "_remote_head", lambda *_: (True, head))
    monkeypatch.setattr("auto_coder.cli_commands_pr_repair.GitHubClient", lambda **_: native)
    from auto_coder.github_app_reviewer import ReviewerAppIdentity

    monkeypatch.setattr(pr_processor, "resolve_reviewer_app_identity", lambda _: ReviewerAppIdentity("fixture-reviewer[bot]", 7))
    run = {"id": 50689531935, "workflow_id": 8, "run_attempt": 2, "status": "completed", "conclusion": "success", "event": "pull_request", "head_sha": head}
    native.actions = SimpleNamespace(list_workflow_runs_for_repo=lambda *a, **kw: {"workflow_runs": [run], "total_count": 1})
    native.checks = SimpleNamespace(list_for_ref=lambda *a, **kw: {"check_runs": [{"id": 17, "app": {"id": 33}, "head_sha": head, "status": "completed", "conclusion": "success"}], "total_count": 1})
    spec = external.ExternalCorrection("owner/repo", 91, job.owner_generation, request.feedback_identities[0].split(":")[-1], head, "operator-91", 50689531935)
    route = pr_processor._select_review_repair_route("owner/repo", native.pr, native)
    assert route.recovered_origin.startswith("operator-recovery-continuation:"), route.reason
    monkeypatch.setattr(pr_processor, "_check_github_actions_status", external._check_github_actions_status)
    run["head_sha"] = request.head_sha
    assert "Current exact-head CI" in command(spec, True).output
    run["head_sha"] = head
    run["conclusion"] = "failure"
    assert "Current exact-head CI" in command(spec, True).output
    run["conclusion"] = "success"
    native.get_pull_request_head_sha_strict = lambda *_: native.pr["head"]["sha"]
    actions = []
    with patch.object(pr_processor, "publish_adversarial_review", return_value=SimpleNamespace(success=True)) as diagnostic:
        pr_processor._verify_pending_local_correction(native, "owner/repo", native.pr, f.config, actions, None)
    diagnostic.assert_called_once()
    assert "completed correction has no retained result commit" in str(actions)
    base = native.pr["base"]["sha"]
    native.pr["base"]["ref"] = "other"
    assert "PR correction origin changed" in command(spec, True).output
    native.pr["base"]["ref"] = request.base_ref
    with patch.object(native, "require_pr_publication_descendant_strict", wraps=native.require_pr_publication_descendant_strict) as compare:

        def reject_base(repo, old, current):
            if (old, current) == (request.base_sha, base):
                raise ValueError("base ancestry unavailable")
            return ingress_support.IngressNative.require_pr_publication_descendant_strict(native, repo, old, current)

        compare.side_effect = reject_base
        assert "base ancestry unavailable" in command(spec, True).output
    preview = command(spec)
    assert preview.exit_code == 0, preview.output
    evidence = json.loads(preview.stdout)["evidence"]
    assert evidence["incarnation"] == repair.incarnation and evidence["run_attempt"] == 2
    assert evidence["recovered_origin"] == "operator-recovery-continuation:" + f.case.record.job_id
    assert evidence["base_sha"] == base
    assert command(spec, True).exit_code == 0
    checkout = tmp_path / "verification-head"
    git(workspace, "worktree", "add", "--detach", str(checkout), head)
    from contextlib import nullcontext

    monkeypatch.setattr(pr_processor, "isolated_pr_head_worktree", lambda *_: nullcontext(checkout))
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda **kw: SimpleNamespace(backend_manager=object()))
    f.config.ENABLE_ADVERSARIAL_VALIDATION = True
    with (
        patch("auto_coder.local_review_validation.run_llm_prompt", return_value=json.dumps({"thread_dispositions": [_disposition(f.thread.id, "ADDRESSED")]})) as review,
        patch.object(pr_processor, "publish_adversarial_review", return_value=SimpleNamespace(success=True)) as publish,
        patch.object(pr_processor, "resolve_addressed_review_threads", return_value=()) as closure,
        patch.object(pr_processor, "run_adversarial_validation") as broad,
        patch("auto_coder.pr_correction_job.offer_pr_correction_job") as offer,
    ):
        processed = ordinary(f)
    assert review.call_count == 1, processed.actions_taken
    assert review.call_args.kwargs["is_noedit"] is True
    publish.assert_called_once()
    closure.assert_not_called()
    assert not publish.call_args.args[3].allows_auto_merge
    assert not f.thread.is_resolved
    assert len(blockers.get_snapshot(*ns).get_open_blockers()) == 1
    broad.assert_not_called()
    offer.assert_not_called()
    assert RepairAllowanceLedger().get_snapshot(*ns).get_outstanding_generation() is None
    assert store.get(request) == repair and f.store.get(job.job_id) == retained
    from auto_coder.local_review_validation import LocalRepairVerificationStore

    checkpoint = LocalRepairVerificationStore(store.path.with_name("local_review_verifications.sqlite3")).get(job.owner_generation, head)
    assert (checkpoint.phase, checkpoint.attempt, checkpoint.published) == ("completed", 1, True)
    assert json.loads(checkpoint.response)["dispositions"][0]["status"] == "ADDRESSED"
