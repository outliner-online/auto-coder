"""Ordinary same-thread review publication and retained identity failures (#3384)."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_coder import local_review_repair, pr_processor
from auto_coder.execution_trace import Outcome
from auto_coder.local_execution_boundary import get_current_local_execution_boundary
from auto_coder.local_job_handoff import LocalJobClaim, LocalJobKind, LocalJobStore
from auto_coder.pr_correction_job import PRCorrectionJobAdapter
from auto_coder.utils import CommandExecutor
from tests import test_cloud_pr_followup as cloud
from tests import test_recovered_synchronous_review_correction as support
from tests.test_codex_exec_cloud_client import DONE, START, THREAD, THREAD_ID, _message, _result
from tests.test_issue_job_workspace import git

pytestmark = cloud.pytestmark
published = cloud.published
client = cloud.client
native_target_test_script = cloud.native_target_test_script
SUMMARY = "ACTION_SUMMARY: Corrected fixture output"


@pytest.fixture
def correction_delivery(published, monkeypatch):
    """Serve one child on the reserved staging ref through the offline CLI boundary."""
    fixture = published
    source = fixture.case.record
    head = fixture.native.pr["head"]["sha"]
    scratch = fixture.root
    git(scratch, "fetch", "origin", source.work_branch)
    git(scratch, "read-tree", head)
    (scratch / "value.txt").write_text("corrected fixture value\n")
    git(scratch, "add", "value.txt")
    staged = git(scratch, "commit-tree", git(scratch, "write-tree"), "-p", head, "-m", "fixture delivery")
    git(fixture.case.remote, "fetch", str(scratch), staged)
    answer = f"PUSHED_COMMIT: {staged}\n{SUMMARY}"

    original = CommandExecutor.run_command

    def command(argv, *args, **kwargs):
        if argv[0] != "fixture-codex":
            return original(argv, *args, **kwargs)
        fixture.calls.append((argv, kwargs["stdin_text"]))
        assert len(fixture.calls) == 1
        assert argv == ["fixture-codex", "exec", "--cloud", "--json", "resume", THREAD_ID, "-"]
        ref = kwargs["stdin_text"].split("Reserved new ref: ")[1].splitlines()[0]
        git(fixture.case.remote, "update-ref", ref, staged, "0" * 40)
        fixture.history("repair", kwargs["stdin_text"], answer)
        output = _result(THREAD, START, _message(answer), DONE)
        kwargs["stdout_observer"](output.stdout.encode())
        boundary = get_current_local_execution_boundary()
        boundary.record_direct_process_completion(boundary.binding.invocation_id)
        boundary.record_violation_observation(boundary.binding.invocation_id)
        return output

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(command))
    return fixture, head, staged


@pytest.mark.parametrize(
    "kind",
    [
        "published_review",
        "identity_retry",
        "identity_native",
        "identity_missing",
        "identity_stale",
        "identity_send",
        "identity_unknown",
        "identity_tree",
        "identity_owner",
        "identity_head",
        "identity_history",
        "identity_allowance",
        "identity_authority",
        "identity_artifact",
        "identity_legacy_artifact",
        "identity_response",
        "restart_unsent",
        "restart_remote_head",
        "restart_workspace_head",
        "restart_base",
        "restart_allowance",
        "restart_late_epoch",
        "restart_late_owner",
        "restart_entered",
        "restart_tree",
    ],
)
def test_review_identity_publication(correction_delivery, monkeypatch, tmp_path, kind):
    fixture, head, staged = correction_delivery
    source = fixture.case.record
    history = fixture.history
    calls = fixture.calls
    identity_case = kind != "published_review"
    legacy = kind in ("identity_retry", "identity_native")
    restart = kind.startswith("restart_")
    recoverable = legacy or kind in ("identity_missing", "identity_legacy_artifact", "restart_unsent")
    # Only the fixture's temporary caller lacks a default Git actor.
    assert Path.cwd().is_relative_to(tmp_path)
    if subprocess.run(["git", "config", "--local", "--get-regexp", "^user\\."], capture_output=True).returncode == 0:
        git(Path.cwd(), "config", "--local", "--remove-section", "user")
    git(Path.cwd(), "config", "--local", "user.useConfigOnly", "true")
    for role in ("AUTHOR", "COMMITTER"):
        for field in ("NAME", "EMAIL"):
            monkeypatch.delenv(f"GIT_{role}_{field}", raising=False)
        assert subprocess.run(["git", "var", f"GIT_{role}_IDENT"], capture_output=True).returncode != 0
    support.ordinary(fixture)
    (job,) = LocalJobStore().discover_unsettled()
    assert job.kind == LocalJobKind.PR_REVIEW_CORRECTION
    assert json.loads(job.invocation_input)["recovered_origin"] == f"cloud-publication:{THREAD_ID}:{source.job_id}"
    config = Path.home() / ".auto-coder/owner/repo/config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    override = '[pr-repair.git-identity]\nname="Review Fixture"\nemail="fixture@example.org"\n'
    config.write_text(override if not identity_case or legacy else override.split("email")[0])
    original_commit = local_review_repair.git_commit_with_retry
    original_push = local_review_repair.git_push
    operations = []
    request = PRCorrectionJobAdapter._request(job)
    repairs = local_review_repair.LocalReviewRepairStore(local_review_repair.local_review_repair_db_path(job.repository))
    caller_config = git(Path.cwd(), "config", "--list")
    global_path = Path.home() / ".gitconfig"
    global_config = global_path.read_bytes() if global_path.exists() else None

    def commit(*args, **kwargs):
        operations.append("commit")
        if legacy and repairs.get(request).phase == "executing":
            if kind == "identity_native":
                # Reproduce the old missing command environment, keeping repair disabled.
                kwargs.pop("commit_env")
                return original_commit(*args, **kwargs)
            return SimpleNamespace(success=False, stderr="Author identity unknown\n\nfatal: unable to auto-detect email address")
        assert kwargs["allow_repair"] is False and kwargs["max_retries"] == 0
        if identity_case:
            assert repairs.get(request).reason == "Identity retry reserved"
        return original_commit(*args, **kwargs)

    def push(**kwargs):
        row = repairs.get(request)
        assert (row.phase, row.publication_send_state, row.local_job_id) == ("publication_pending", "entered", job.job_id)
        assert kwargs["expected_remote_sha"] == head
        assert kwargs["branch"] == f"{row.result_sha}:{source.work_branch}"
        operations.append("push")
        return original_push(**kwargs)

    monkeypatch.setattr(local_review_repair, "git_commit_with_retry", commit)
    monkeypatch.setattr(local_review_repair, "git_push", push)

    if kind == "identity_legacy_artifact":
        original_invoke = PRCorrectionJobAdapter.invoke_at_provider_entry

        def record_legacy_output(adapter, record, checkpoint):
            execution = original_invoke(adapter, record, checkpoint)
            artifact = json.loads(execution.output)
            assert artifact.pop("terminal_response") == SUMMARY
            return replace(execution, output=json.dumps(artifact, sort_keys=True))

        with monkeypatch.context() as legacy_writer:
            legacy_writer.setattr(PRCorrectionJobAdapter, "invoke_at_provider_entry", record_legacy_output)
            assert cloud.run_job(fixture, job) == 1
    else:
        assert cloud.run_job(fixture, job) == 1
    completed = fixture.store.get(job.job_id)
    assert len(calls) == 1
    assert cloud.run_job(fixture, job) == 0
    if identity_case:
        failed_artifact = fixture.store.get_result_artifact(completed.result_reference)
        assert failed_artifact is not None
        assert json.loads(failed_artifact.output).get("terminal_response") == (None if kind == "identity_legacy_artifact" else SUMMARY)
        row = repairs.get(request)
        assert (row.phase, row.result_sha, row.publication_started, row.publication_send_state) == ("indeterminate", "", False, "not_entered")
        assert row.local_job_id == completed.job_id and completed.owner_incarnation == f"{row.incarnation}:{completed.owner_generation}"
        assert row.workspace_path == completed.workspace_path
        workspace = Path(row.workspace_path)
        assert git(workspace, "rev-parse", "HEAD") == head
        assert git(workspace, "write-tree") == git(fixture.case.remote, "rev-parse", staged + "^{tree}")
        assert git(workspace, "diff", "--name-only") == ""
        assert operations == (["commit"] if legacy else [])
        assert "identity" in row.reason
        if kind == "identity_native":
            assert "auto-detection is disabled" in row.reason
        assert fixture.store.settle(LocalJobClaim(completed, True), "PR validation wake scheduled")
        config.write_text(override)
        if restart:
            from auto_coder import review_identity_recovery

            failed_job = fixture.store.get(job.job_id)
            failed_artifact = fixture.store.get_result_artifact(completed.result_reference)
            assert failed_artifact is not None

            class CheckpointInterrupted(BaseException):
                pass

            def stop_before_send(saved_request, store, pending, root, **kwargs):
                assert saved_request == request
                assert store.get(request) == pending
                assert (pending.phase, pending.publication_started, pending.publication_send_state) == ("publication_pending", True, "not_entered")
                assert root == workspace
                raise CheckpointInterrupted

            with monkeypatch.context() as interrupted:
                interrupted.setattr(review_identity_recovery, "_send_pending_publication", stop_before_send)
                with pytest.raises(CheckpointInterrupted):
                    support.ordinary(fixture)
            assert operations == ["commit"]
            assert git(fixture.case.remote, "rev-parse", source.work_branch) == head
            checkpoint = repairs.get(request)
            candidate = checkpoint.result_sha
            assert git(workspace, "rev-parse", "HEAD") == candidate
            assert git(workspace, "show", "-s", "--format=%P %T", candidate) == f"{head} {git(fixture.case.remote, 'rev-parse', staged + '^{tree}')}"
            # Ordinary ingress builds a new adapter over reopened stores.
            fixture.store = LocalJobStore()
            repairs = local_review_repair.LocalReviewRepairStore(repairs.path)
            assert repairs.get(request) == checkpoint
            assert fixture.store.get(job.job_id) == failed_job
            assert fixture.store.get_result_artifact(completed.result_reference) == failed_artifact
            assert job.job_id not in {record.job_id for record in fixture.store.discover_unsettled()}
            if kind == "restart_remote_head":
                git(fixture.case.remote, "update-ref", "refs/heads/" + source.work_branch, staged, head)
            if kind == "restart_workspace_head":
                git(workspace, "update-ref", "HEAD", head, candidate)
            if kind == "restart_base":
                fixture.native.pr["base"]["sha"] = "a" * 40
            if kind == "restart_allowance":
                ledger = local_review_repair.RepairAllowanceLedger()
                with ledger._connect() as db:
                    db.execute("UPDATE generations SET owning_identity='other' WHERE generation_id=?", (completed.owner_generation,))
            if kind == "restart_entered":
                assert repairs.mark_publication_send_entered(request, checkpoint)
            if kind == "restart_tree":
                wrong_tree = git(workspace, "rev-parse", head + "^{tree}")
                wrong_candidate = git(workspace, "-c", "user.name=Review Fixture", "-c", "user.email=fixture@example.org", "commit-tree", wrong_tree, "-p", head, "-m", "Invalid checkpoint fixture")
                git(workspace, "update-ref", "HEAD", wrong_candidate, candidate)
                with repairs._connect() as db:
                    db.execute("UPDATE local_review_repair_attempts SET result_sha=? WHERE local_job_id=?", (wrong_candidate, job.job_id))
        if kind == "identity_head":
            git(fixture.case.remote, "update-ref", "refs/heads/" + source.work_branch, staged, head)
        if kind == "identity_history":
            history.rows["repair"][-1] = history.rows["repair"][-1].replace(staged.encode(), b"a" * 40)
        if kind == "identity_response":
            previous = history.rows["repair"][-1]
            history.rows["repair"][-1] = previous.replace(SUMMARY.encode(), b"ACTION_SUMMARY: Different response")
            assert history.rows["repair"][-1] != previous
        if kind == "identity_allowance":
            ledger = local_review_repair.RepairAllowanceLedger()
            with ledger._connect() as db:
                db.execute("UPDATE generations SET owning_identity='other' WHERE generation_id=?", (completed.owner_generation,))
        if kind == "identity_authority":
            monkeypatch.setattr("auto_coder.pr_repair_finalizer.resolve_controller_git_identity", lambda _: None)
        if kind == "identity_stale":
            fixture.native.pr["base"]["sha"] = "a" * 40
        if kind == "identity_artifact":
            with fixture.store._connect() as db:
                db.execute("UPDATE local_job_results SET output='{}' WHERE artifact_id=?", (completed.result_reference,))
        if kind in ("identity_send", "identity_unknown"):
            with repairs._connect() as db:
                db.execute("UPDATE local_review_repair_attempts SET publication_send_state=?", ("entered" if kind == "identity_send" else "unknown",))
        if kind == "identity_tree":
            (workspace / "value.txt").write_text("different output")
            git(workspace, "add", "value.txt")
        if kind == "identity_owner":
            with fixture.store._connect() as db:
                db.execute("UPDATE local_jobs SET owner_incarnation='replacement' WHERE job_id=?", (job.job_id,))
        before = repairs.get(request)
        original_job = fixture.store.get(job.job_id)
        original_artifact = fixture.store.get_result_artifact(completed.result_reference)
        operations.clear()
        late_changes = []
        late_authority_change = kind in ("restart_late_epoch", "restart_late_owner")
        if late_authority_change:
            original_guard = local_review_repair.assess_local_pr_automation

            def change_authority_before_send(repository, number, root, source_head, candidate_head):
                decision = original_guard(repository, number, root, source_head, candidate_head)
                assert decision is None
                assert repairs.get(request) == checkpoint
                assert (source_head, candidate_head) == (head, candidate)
                if kind == "restart_late_epoch":
                    ledger = local_review_repair.RepairAllowanceLedger()
                    with ledger._connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        assert db.execute("UPDATE namespaces SET epoch=epoch+1 WHERE repository=? AND pr_number=?", (repository, number)).rowcount == 1
                else:
                    with fixture.store._operation_connection() as db:
                        db.execute("BEGIN IMMEDIATE")
                        assert db.execute("UPDATE local_jobs SET owner_incarnation='replacement' WHERE job_id=?", (job.job_id,)).rowcount == 1
                late_changes.append(candidate_head)
                return decision

            monkeypatch.setattr(local_review_repair, "assess_local_pr_automation", change_authority_before_send)
        # A later pass may independently acquire authority at the new epoch.
        for index in range(1 if late_authority_change else 2):
            support.ordinary(fixture)
            if late_authority_change:
                assert late_changes == [candidate]
                assert operations == []
                assert repairs.get(request) == checkpoint
            if index == 0 and recoverable:
                if restart:
                    assert operations == ["push"]
                    assert git(fixture.case.remote, "rev-parse", source.work_branch) == candidate
                assert any(event.stage_id == "pr.repair-delegation" and event.outcome == Outcome.DEFERRED and (event.facts or {}).get("route_disposition") == "RECOVERED_SYNCHRONOUS" and (event.facts or {}).get("local_phase") == "awaiting_validation" for event in fixture.events)
            assert cloud.run_job(fixture, job) == 0
        assert len(calls) == 1
        if kind == "restart_late_owner":
            assert fixture.store.get(job.job_id).owner_incarnation == "replacement"
        else:
            assert fixture.store.get(job.job_id) == original_job
        assert fixture.store.get_result_artifact(completed.result_reference) == original_artifact
        if not recoverable:
            assert repairs.get(request) == before
            assert operations == []
            assert git(fixture.case.remote, "rev-parse", source.work_branch) == (staged if kind in ("identity_head", "restart_remote_head") else head)
            if restart or kind == "identity_response":
                assert not any(event.stage_id == "pr.repair-delegation" and (event.facts or {}).get("local_phase") == "awaiting_validation" for event in fixture.events)
            if restart:
                generation = local_review_repair.RepairAllowanceLedger().get_snapshot("https://api.github.com", job.repository, 91).get_outstanding_generation()
                assert generation.generation_id == completed.owner_generation
                assert generation.owning_identity == ("other" if kind == "restart_allowance" else "local-review-repair")
                assert generation.lifecycle_state.value == "CONFIRMED_DELIVERED"
            return
    assert operations == (["push"] if restart else ["commit", "push"])
    row = repairs.get(request)
    assert row.phase == "awaiting_validation"
    if restart:
        assert row.result_sha == candidate
    assert git(fixture.case.remote, "show", "-s", "--format=%P %T %an %ae %cn %ce", row.result_sha) == f"{head} {git(fixture.case.remote, 'rev-parse', staged + '^{tree}')} Review Fixture fixture@example.org Review Fixture fixture@example.org"
    assert git(Path.cwd(), "config", "--list") == caller_config
    assert (global_path.read_bytes() if global_path.exists() else None) == global_config
    generation = local_review_repair.RepairAllowanceLedger().get_snapshot("https://api.github.com", job.repository, 91).get_outstanding_generation()
    assert (generation.generation_id, generation.lifecycle_state.value, generation.observed_baseline) == (completed.owner_generation, "PENDING_REVALIDATION", head)
    advanced = git(fixture.case.remote, "rev-parse", source.work_branch)
    assert advanced != head and git(fixture.case.remote, "rev-parse", advanced + "^") == head
    fixture.native.pr["head"]["sha"] = advanced
    route = pr_processor._select_review_repair_route("owner/repo", fixture.native.pr, fixture.native)
    assert route.recovered_origin == json.loads(job.invocation_input)["recovered_origin"], route
    assert len(calls) == 1
    with fixture.store._connect() as db:
        sends = db.execute("SELECT job_id, thread_id, native_turn FROM cloud_pr_sends").fetchall()
    assert [tuple(row) for row in sends] == [(job.job_id, THREAD_ID, "repair")]
