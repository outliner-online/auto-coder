"""Joined durable local PR repair lifecycle regressions for Issue #2562.

These tests deliberately control only GitHub observations and the editing
transport. Admission, SQLite claims, the runner, immutable artifact producer,
Git commit/push finalizer, and wake/settlement transitions are production code.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_observation import CIConclusion
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.github_pending_work import PendingWorkStore
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobState, LocalJobStore
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.local_job_workspace_cleanup import authenticated_successful_disposition, authenticated_unsuccessful_disposition
from auto_coder.local_pr_repair_recovery import LOCAL_PR_REPAIR_FINALIZATION_EFFECT, LocalPRRepairFinalizationHandler, rediscover_pr_repair_finalizations
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer
from auto_coder.pr_processor import ClaimedReviewThreadGateState
from auto_coder.pr_repair_finalizer import PRRepairJobFinalizer, PRRepairPublicationDisposition, PRRepairTargetObservation
from auto_coder.pr_repair_workspace import PRRepairWorkspaceProducer
from auto_coder.util.gh_cache import GitHubClient, ReviewThread
from tests.test_local_conflict_repair_job import git as conflict_git
from tests.test_local_conflict_repair_job import history
from tests.test_z_local_ci_repair_job import Harness, git, metadata, wait_until

pytestmark = [pytest.mark.pr_repair_contract, pytest.mark.usefixtures("repair_controller_identity")]


def _assert_fresh_h2_gates(h2: str, invalidation_path: Path, pr_number: int) -> None:
    """Drive the normal post-wake PR entry with stale and current evidence."""
    from auto_coder.ci_observation import ObservationAvailability
    from tests.test_pr_lifecycle_contract import _snapshot, run_public_ci_consumer

    restarted = DurableInvalidationQueue(invalidation_path)
    restarted.recover("owner/repo")
    claimed = restarted.claim("owner/repo")
    assert claimed is not None and claimed.identity == EntityIdentity("owner/repo", "pr", pr_number)
    assert restarted.begin_processing(claimed)

    stale_green = _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS)
    stale_result, stale_merge, _ = run_public_ci_consumer(stale_green, head=h2, pr_number=pr_number)
    stale_merge.assert_not_called()
    assert stale_result.outcome.value == "deferred"

    pending_h2 = _snapshot(ObservationAvailability.KNOWN, CIConclusion.PENDING, head_sha=h2)
    pending_result, pending_merge, _ = run_public_ci_consumer(pending_h2, head=h2, pr_number=pr_number)
    pending_merge.assert_not_called()
    assert pending_result.outcome.value == "deferred"

    green_h2 = _snapshot(ObservationAvailability.KNOWN, CIConclusion.SUCCESS, head_sha=h2)
    blocked = ClaimedReviewThreadGateState(
        blocking_unresolved=(ReviewThread(id="h2-blocking-thread"),),
        has_blocking_unresolved=True,
    )
    review_result, review_blocked_merge, _ = run_public_ci_consumer(green_h2, head=h2, pr_number=pr_number, thread_state=blocked)
    review_blocked_merge.assert_not_called()
    assert review_result.outcome.value != "success"

    merged_result, eligible_merge, _ = run_public_ci_consumer(
        green_h2,
        head=h2,
        pr_number=pr_number,
        thread_state=ClaimedReviewThreadGateState(),
    )
    assert eligible_merge.call_count == 1, (merged_result.outcome, merged_result.actions_taken, merged_result.error)
    assert merged_result.outcome.value == "success"
    assert restarted.complete(claimed) is False
    assert restarted.pending_count("owner/repo") == 0


def _remote_observer(remote: Path, base: str):  # type: ignore[no-untyped-def]
    def observe(repository: str, number: int) -> PRRepairTargetObservation:
        head = git(remote, "rev-parse", "refs/heads/feature")
        return PRRepairTargetObservation(repository, number, "owner/repo", "feature", head, "owner/repo", "main", base, True, False, True)

    return observe


def _install_remote_history(client: Mock, remote: Path, base: str) -> None:
    """Observe the actual remote history before the durable editor can enter."""

    def observe(repository: str, number: int) -> PRCommitHistory:
        assert (repository, number) == ("owner/repo", 7)
        head = git(remote, "rev-parse", "refs/heads/feature")
        commits = tuple(PRCommit(sha, git(remote, "show", "-s", "--format=%B", sha)) for sha in git(remote, "rev-list", "--reverse", f"{base}..{head}").splitlines())
        return PRCommitHistory(head, len(commits), commits)

    client.get_pr_automation_history_strict.side_effect = observe


def test_ci_public_origin_runs_claim_artifact_publication_and_fresh_head_gate(tmp_path: Path, _use_real_commands) -> None:
    harness = Harness.create(tmp_path)
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", 17)
    harness.implementation_execution_id = slots.start_execution(owner) or ""
    assert harness.implementation_execution_id
    job_id = harness.offer_from_pr_handler()
    wakes: list[str] = []
    invalidation_path = tmp_path / "invalidations.sqlite3"
    invalidations = DurableInvalidationQueue(invalidation_path)
    runner = harness.runner()

    assert runner.poll() == 1
    wait_until(lambda: runner.active_count() == 0)
    produced = harness.store.get(job_id)
    assert produced is not None and produced.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    artifact = harness.store.get_result_artifact(produced.result_reference)
    assert artifact is not None
    verified = PRRepairWorkspaceProducer(harness.store, harness.root / "workspaces").revalidate_result(produced, artifact)
    assert verified.manifest.job_id == job_id
    assert harness.editor_calls == 1
    git(Path(verified.manifest.workspace), "config", "user.email", "test@example.com")
    git(Path(verified.manifest.workspace), "config", "user.name", "Test")

    finalizer = PRRepairJobFinalizer(
        harness.store,
        _remote_observer(harness.remote, harness.base),
        lambda repository, number, head: not wakes.append(head) and invalidations.invalidate(EntityIdentity(repository, "pr", number)),
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    )
    publication = finalizer.finalize(job_id)
    runner.close()

    assert publication.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert publication.candidate_sha != harness.head
    assert git(harness.remote, "rev-parse", "refs/heads/feature") == publication.candidate_sha
    assert wakes == [publication.candidate_sha]
    assert harness.store.get(job_id).state is LocalJobState.SETTLED  # type: ignore[union-attr]
    assert slots.active_execution_ids(owner) == ()
    _assert_fresh_h2_gates(publication.candidate_sha, invalidation_path, 17)


@pytest.mark.parametrize(
    "scenario",
    [
        "published",
        "up-to-date",
        "missing-at-admission",
        "malformed-tip-at-admission",
        "wrong-ref-at-admission",
        "moved-at-admission",
        "moved-before-preparation",
        "moved-at-editor",
        "moved-at-editor-recovery",
        "missing-at-editor",
        "missing-at-publication",
        "moved-at-publication",
        "false-push",
    ],
)
def test_conflict_public_origin_runs_real_merge_artifact_and_exact_h2_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _use_real_commands,
    scenario: str,
) -> None:
    from auto_coder import pr_processor

    root, head, base = history(tmp_path)
    remote = tmp_path / "origin.git"
    ancestor = git(root, "merge-base", head, base)
    moved_at_editor = scenario in {"moved-at-editor", "moved-at-editor-recovery"}
    moved_before_entry = scenario == "moved-before-preparation" or moved_at_editor
    if moved_before_entry:
        git(root, "commit", "--allow-empty", "-m", "advance main")
        advanced = git(root, "rev-parse", "HEAD")
    if scenario == "up-to-date":
        git(remote, "update-ref", "refs/heads/main", ancestor)
        base = ancestor
    unrelated_head = conflict_git(root, "rev-parse", "HEAD").stdout.strip()
    metadata_value = {
        "number": 7,
        "state": "open",
        "merged": False,
        "title": "Conflict",
        "body": "<!-- auto-coder:local-llm -->",
        "labels": [],
        "mergeable": False,
        "mergeStateStatus": "DIRTY",
        "user": {"login": "human"},
        "head": {"repo": {"full_name": "owner/repo"}, "ref": "feature", "sha": head},
        "base": {"repo": {"full_name": "owner/repo"}, "ref": "main", "sha": ancestor},
    }
    github = Mock(token="token")
    github.get_authenticated_controller_identity.return_value = ControllerIdentity("controller", account_id=101)
    github.get_authenticated_user_login.return_value = "controller"
    github.get_pr_comments.return_value = []
    github.get_pr_comments_strict.return_value = []
    github.get_pull_request_metadata_strict.side_effect = lambda *_: {**metadata_value, "head": {**metadata_value["head"], "sha": git(remote, "rev-parse", "refs/heads/feature")}}
    github.get_branch_tip_sha_strict.side_effect = lambda repository, branch: GitHubClient.get_branch_tip_sha_strict(github, repository, branch)
    github._credential_for.return_value.token = ""
    ref_reads = 0

    def branch_request(method: str, url: str, **kwargs) -> httpx.Response:
        nonlocal ref_reads
        assert (method, url) == ("GET", "https://api.github.com/repos/owner/repo/git/ref/heads/main")
        assert not kwargs["follow_redirects"]
        assert kwargs["headers"]["Cache-Control"] == "no-cache"
        github._credential_for.assert_called_with("owner/repo", {"contents": "read"})
        ref_reads += 1
        if ref_reads == 2 and scenario == "moved-at-admission":
            git(remote, "update-ref", "refs/heads/main", head)
        if (ref_reads == 3 and scenario == "moved-before-preparation") or (ref_reads == 4 and moved_at_editor):
            git(root, "push", "origin", f"{advanced}:refs/heads/main")
        request = httpx.Request(method, url)
        if scenario == "missing-at-admission" or (scenario == "missing-at-editor" and ref_reads >= 4) or (scenario == "missing-at-publication" and ref_reads >= 5):
            return httpx.Response(404, request=request)
        ref = "refs/heads/other" if scenario == "wrong-ref-at-admission" else "refs/heads/main"
        sha = {"value": base} if scenario == "malformed-tip-at-admission" else git(remote, "rev-parse", "refs/heads/main")
        return httpx.Response(200, request=request, json={"ref": ref, "object": {"type": "commit", "sha": sha}})

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", branch_request)
    _install_remote_history(github, remote, base)
    api = Mock()
    api.pulls.get.return_value = metadata_value
    github.api_for.return_value = api
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(root)
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", 7)
    execution_id = slots.start_execution(owner)
    assert execution_id

    def process(execution: str):
        with (
            patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=github),
            patch("auto_coder.pr_processor._selected_local_backend_name", return_value="codex"),
            patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
            patch("auto_coder.pr_processor._reject_unsafe_codex_cloud_pr", return_value=SimpleNamespace(metadata_error=None, actions=[], authoritative_pr_data=metadata_value, closed=False)),
            patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
            patch("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress"),
        ):
            return pr_processor.process_pull_request(
                github,
                AutomationConfig(),
                "owner/repo",
                metadata_value,
                local_repair_context=pr_processor.LocalPRRepairContext(LocalJobStore(), execution),
            )

    admission = process(execution_id)
    assert admission.repair_result is not None
    store = LocalJobStore()
    if scenario in {"missing-at-admission", "malformed-tip-at-admission", "wrong-ref-at-admission", "moved-at-admission"}:
        assert admission.repair_result.disposition.value == "deferred"
        assert ("identity changed" if scenario == "moved-at-admission" else "unavailable") in admission.repair_result.reason
        assert ref_reads == (2 if scenario == "moved-at-admission" else 1)
        assert store.discover_unsettled() == ()
        return
    job = store.get(admission.repair_result.receipt)
    assert job is not None and job.kind is LocalJobKind.PR_MERGE_CONFLICT
    assert admission.repair_result.local_handoff.base_identity == base
    editor_calls = 0

    def edit(_prompt: str, workspace: Path) -> str:
        nonlocal editor_calls
        editor_calls += 1
        (workspace / "shared.txt").write_text("feature and base resolved\n", encoding="utf-8")
        return "ACTION_SUMMARY: resolved conflict"

    with patch("auto_coder.pr_repair_guard.check_pr_repair_exhaustion", return_value=None):
        adapters = build_pr_local_job_adapters(
            github,
            AutomationConfig(),
            store,
            repository_path=root,
            conflict_editor_factory=lambda _backend, _job: edit,
            conflict_workspace_producer=PRRepairWorkspaceProducer(store, tmp_path / "workspaces"),
        )
        runner = LocalJobRunner(store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters=adapters)
        interrupted_checkpoint = scenario == "moved-at-editor-recovery"
        with patch.object(store, "record_result", return_value=False) if interrupted_checkpoint else nullcontext():
            assert runner.poll() == 1
            wait_until(lambda: runner.active_count() == 0)
        if interrupted_checkpoint:
            unrecorded = store.get(job.job_id)
            assert unrecorded is not None and unrecorded.state is LocalJobState.RUNNING and not unrecorded.result_reference
            with patch("auto_coder.local_job_runner.runner_owner_alive", return_value=False):
                runner.recover_unsettled()

    wakes: list[str] = []
    invalidation_path = tmp_path / "invalidations.sqlite3"
    invalidations = DurableInvalidationQueue(invalidation_path)
    retained = store.get(job.job_id)
    assert retained is not None
    if scenario == "moved-at-publication":
        git(remote, "update-ref", "refs/heads/main", head)
    if scenario == "false-push":
        monkeypatch.setattr("auto_coder.pr_repair_finalizer.git_push", lambda **_: Mock(success=True))
    finalizer = build_pr_repair_finalizer(
        github,
        store,
        lambda repository, number, h2: not wakes.append(h2) and invalidations.invalidate(EntityIdentity(repository, "pr", number)),
        implementation_slots=slots,
    )
    if moved_before_entry or scenario == "missing-at-editor":
        pending = PendingWorkStore(tmp_path / "stale-finalization.sqlite3")
        identities = rediscover_pr_repair_finalizations("owner/repo", store, pending)
        key = (job.job_id, retained.execution_incarnation)
        assert ref_reads == (3 if scenario == "moved-before-preparation" else 4)
        assert not retained.provider_entered and editor_calls == 0
        assert all(store.get_effect_strict(*key, effect) is None for effect in ("commit", "push", "ci_wake"))
        assert git(remote, "rev-parse", "feature") == head
        if scenario == "missing-at-editor":
            assert retained.state is LocalJobState.PENDING
            assert not identities and retained.invocation_outcome is None
            assert slots.active_execution_ids(owner) == (execution_id,)
            runner.close()
            return

        assert retained.invocation_outcome is InvocationOutcome.SUPERSEDED
        assert retained.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
        artifact = store.get_execution_result_artifact(*key)
        assert artifact is not None and artifact.output == advanced
        (identity,) = identities
        obligation = pending.get(identity)
        assert obligation is not None
        outcome = LocalPRRepairFinalizationHandler("owner/repo", store, finalizer).recover(obligation)
        assert outcome.completed_effects == (LOCAL_PR_REPAIR_FINALIZATION_EFFECT,)
        settled = store.get(job.job_id)
        assert settled is not None and settled.state is LocalJobState.SETTLED
        assert authenticated_successful_disposition(store, settled) is None
        assert authenticated_unsuccessful_disposition(store, settled) == (settled.result_reference, "superseded")
        assert slots.active_execution_ids(owner) == ()
        assert not wakes
        assert all(store.get_effect_strict(*key, effect) is None for effect in ("commit", "push", "ci_wake"))

        fresh_execution = slots.start_execution(owner)
        assert fresh_execution
        fresh = process(fresh_execution).repair_result
        assert fresh is not None and fresh.local_handoff is not None
        assert fresh.receipt != job.job_id and fresh.local_handoff.base_identity == advanced
        with patch("auto_coder.pr_repair_guard.check_pr_repair_exhaustion", return_value=None):
            assert runner.poll() == 1
            wait_until(lambda: runner.active_count() == 0)
        runner.close()
        fresh_job = store.get(fresh.receipt)
        assert fresh_job is not None and fresh_job.invocation_outcome is InvocationOutcome.COMPLETED
        assert editor_calls == 1
        assert git(Path(fresh_job.workspace_path), "rev-parse", "MERGE_HEAD") == advanced
        assert git(remote, "rev-parse", "feature") == head
        return

    git(Path(retained.workspace_path), "config", "user.email", "test@example.com")
    git(Path(retained.workspace_path), "config", "user.name", "Test")
    publication = finalizer.finalize(job.job_id)
    runner.close()
    if scenario != "published":
        expected = {
            "up-to-date": PRRepairPublicationDisposition.NO_CHANGE,
            "missing-at-publication": PRRepairPublicationDisposition.PENDING,
            "moved-at-publication": PRRepairPublicationDisposition.STALE,
            "false-push": PRRepairPublicationDisposition.PENDING,
        }
        assert publication.disposition is expected[scenario]
        assert git(remote, "rev-parse", "refs/heads/feature") == head
        assert wakes == []
        assert store.get_effect_strict(job.job_id, retained.execution_incarnation, "ci_wake") is None
        push = store.get_effect_strict(job.job_id, retained.execution_incarnation, "push")
        if scenario == "false-push":
            assert push is not None and push.state == "pending"
            assert publication.candidate_sha
            assert finalizer.finalize(job.job_id).disposition is PRRepairPublicationDisposition.PENDING
        else:
            assert push is None
            assert store.get_effect_strict(job.job_id, retained.execution_incarnation, "commit") is None
        if scenario == "up-to-date":
            assert retained.invocation_outcome is InvocationOutcome.NO_CHANGE
            assert not retained.provider_entered
            assert editor_calls == 0
            assert conflict_git(Path(retained.workspace_path), "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode != 0
            assert slots.active_execution_ids(owner) == ()
            settled = store.get(job.job_id)
            assert settled is not None and settled.state is LocalJobState.SETTLED
            assert authenticated_successful_disposition(store, settled) == (settled.result_reference, "no_change")
            assert finalizer.finalize(job.job_id).disposition is PRRepairPublicationDisposition.NO_CHANGE
        else:
            assert editor_calls == 1
        return
    assert publication.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert editor_calls == 1
    assert git(remote, "rev-parse", "refs/heads/feature") == publication.candidate_sha
    workspace = Path(store.get(job.job_id).workspace_path)  # type: ignore[union-attr]
    assert git(workspace, "show", "-s", "--format=%P", publication.candidate_sha).split() == [head, base]
    assert (workspace / "shared.txt").read_text(encoding="utf-8") == "feature and base resolved\n"
    assert conflict_git(root, "rev-parse", "HEAD").stdout.strip() == unrelated_head
    assert wakes == [publication.candidate_sha]
    assert store.get(job.job_id).state is LocalJobState.SETTLED  # type: ignore[union-attr]
    assert slots.active_execution_ids(owner) == ()
    _assert_fresh_h2_gates(publication.candidate_sha, invalidation_path, 7)


def test_conflict_terminal_failure_recovery_retires_exact_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _use_real_commands) -> None:
    """A definite adapter failure is recoverably final, unlike unknown entry."""
    from auto_coder import pr_processor
    from auto_coder.pr_processor import _start_mergeability_remediation

    root, head, base = history(tmp_path)
    remote = tmp_path / "origin.git"
    metadata_value = {
        "number": 7,
        "state": "open",
        "merged": False,
        "title": "Conflict",
        "body": "",
        "user": {"login": "human"},
        "head": {"repo": {"full_name": "owner/repo"}, "ref": "feature", "sha": head},
        "base": {"repo": {"full_name": "owner/repo"}, "ref": "main", "sha": base},
    }
    github = Mock(token="token")
    github.get_branch_tip_sha_strict.return_value = base
    github.get_pull_request_metadata_strict.return_value = metadata_value
    _install_remote_history(github, remote, base)
    api = Mock()
    api.pulls.get.return_value = metadata_value
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(root)
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", 7)
    execution_id = slots.start_execution(owner)
    assert execution_id

    with (
        pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(LocalJobStore(), execution_id)),
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=github),
        patch("auto_coder.pr_processor.get_ghapi_client", return_value=api),
        patch("auto_coder.pr_processor._selected_local_backend_name", return_value="codex"),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
    ):
        admission = _start_mergeability_remediation(7, "DIRTY", "owner/repo")

    assert admission.repair_result is not None
    store = LocalJobStore()
    job = store.get(admission.repair_result.receipt)
    assert job is not None
    editor_calls = 0

    def leave_markers(_prompt: str, _workspace: Path) -> str:
        nonlocal editor_calls
        editor_calls += 1
        return "ACTION_SUMMARY: attempted resolution"

    with patch("auto_coder.pr_repair_guard.check_pr_repair_exhaustion", return_value=None):
        adapters = build_pr_local_job_adapters(
            github,
            AutomationConfig(),
            store,
            repository_path=root,
            conflict_editor_factory=lambda _backend, _job: leave_markers,
            conflict_workspace_producer=PRRepairWorkspaceProducer(store, tmp_path / "failed-workspaces"),
        )
        runner = LocalJobRunner(store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters=adapters)
        assert runner.poll() == 1
        wait_until(lambda: runner.active_count() == 0)
        runner.close()

    recorded = store.get(job.job_id)
    assert recorded is not None and recorded.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    assert recorded.invocation_outcome.value == "failed"
    artifact = store.get_result_artifact(recorded.result_reference)
    assert artifact is not None and "failed" in artifact.output
    assert editor_calls == 1

    reopened = LocalJobStore(store.path)
    pending = PendingWorkStore(tmp_path / "failed-pending.sqlite3")
    identity = rediscover_pr_repair_finalizations("owner/repo", reopened, pending)[0]
    obligation = pending.get(identity)
    assert obligation is not None
    observer = Mock(side_effect=AssertionError("terminal failure must not observe or publish"))
    wake = Mock(side_effect=AssertionError("terminal failure must not wake H2"))
    finalizer = PRRepairJobFinalizer(
        reopened,
        observer,
        wake,
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    )
    handler = LocalPRRepairFinalizationHandler("owner/repo", reopened, finalizer)
    first = handler.recover(obligation)
    second = handler.recover(obligation)

    assert first.completed_effects == second.completed_effects == (LOCAL_PR_REPAIR_FINALIZATION_EFFECT,)
    settled = reopened.get(job.job_id)
    assert settled is not None and settled.state is LocalJobState.SETTLED
    assert settled.result_reference == artifact.artifact_id
    assert reopened.get_result_artifact(artifact.artifact_id) == artifact
    assert git(remote, "rev-parse", "refs/heads/feature") == head
    assert editor_calls == 1
    observer.assert_not_called()
    wake.assert_not_called()
    assert slots.active_execution_ids(owner) == ()
    assert slots.start_execution(owner) is not None


@pytest.mark.parametrize("fault", ["resume", "lost_receipt", "interrupted", "push", "pending", "missing", "legacy", "workspace", "protection", "index", "files", "base", "head", "identity", "hook"])
def test_explicit_ci_restart_dispatch_fence(tmp_path, monkeypatch, _use_real_commands, _use_real_sleep, fault):
    import os
    import shutil
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from auto_coder.automation_config import CandidateProcessingResult
    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.controller_git_identity import ControllerGitIdentity
    from auto_coder.git_branch import git_commit_with_retry
    from auto_coder.local_job_handoff import LocalJobClaim
    from auto_coder.pr_repair_dispatch import LocalPRRepairHandoff, PRRepairResult, RepairDisposition, RepairKind

    harness = Harness.create(tmp_path)
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    harness.implementation_execution_id = slots.start_execution(ImplementationOwner("pr", 17)) or ""
    job_id = harness.offer_from_pr_handler()
    runner = harness.runner()
    assert runner.poll() == 1
    wait_until(lambda: runner.active_count() == 0)
    runner.close()
    job = harness.store.get(job_id)
    assert job and job.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING and harness.editor_calls == 1
    workspace = Path(job.workspace_path)
    commands = tmp_path / "commands"
    commands.touch()
    wrapper = tmp_path / "git"
    wrapper.write_text(f'#!/bin/sh\nfor arg do case "$arg" in commit|push) echo "$arg" >> "{commands}"; break;; esac; done\nexec "{shutil.which("git")}" "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    remote = harness.remote
    observe = _remote_observer(remote, harness.base)
    with patch.object(harness.store, "authorize_ci_commit_dispatch", side_effect=RuntimeError("before dispatch")):
        first = PRRepairJobFinalizer(harness.store, observe, lambda *_: False).finalize(job_id)
    assert first.diagnostic == "before dispatch"
    assert commands.read_text() == ""
    assert git(workspace, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature") == harness.head
    assert git(workspace, "show", ":feature.txt") == "repaired"
    store = LocalJobStore(harness.store.path)
    key = (job_id, job.execution_incarnation)
    prepared = store.get_effect_strict(*key, "commit")
    assert prepared and prepared.state == "pending"
    if fault in {"push", "pending"}:
        assert store.record_effect(LocalJobClaim(job, True), "push", "indeterminate" if fault == "push" else "pending", "unknown")
    elif fault in {"missing", "legacy"}:
        legacy = PRRepairJobFinalizer._evidence(artifact_id=job.result_reference, expected_parents=[harness.head], changed_files=["feature.txt"], head_ref="feature")
        assert store.record_effect(LocalJobClaim(job, True), "commit", "pending", legacy if fault == "legacy" else "{}")
        prepared = store.get_effect_strict(*key, "commit")
    elif fault == "protection":
        workspace.parent.chmod(0o755)
    elif fault == "workspace":
        original = workspace.with_name("original")
        workspace.rename(original)
        shutil.copytree(original, workspace)
    elif fault == "index":
        git(workspace, "reset", "HEAD", "--", "feature.txt")
    elif fault == "files":
        (workspace / "feature.txt").write_text("different\n")
    elif fault == "head":
        git(workspace, "update-ref", "HEAD", harness.base)
    elif fault == "identity":
        monkeypatch.setattr("auto_coder.pr_repair_finalizer.resolve_controller_git_identity", lambda repo: ControllerGitIdentity(repo, "another[bot]", 23, 41))
    elif fault == "hook":
        hook = workspace / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)

    lost = []
    if fault == "lost_receipt":
        retain = store.record_effect

        def lose_once(claim, name, state, evidence=""):
            if name == "commit" and state == "completed" and not lost:
                lost.append(git(workspace, "rev-parse", "HEAD"))
                return False
            return retain(claim, name, state, evidence)

        monkeypatch.setattr(store, "record_effect", lose_once)

    competing = []

    def enter_during_dispatch(*args, **kwargs):
        competing.append(PRRepairJobFinalizer(LocalJobStore(store.path), observe, lambda *_: False).finalize(job_id))
        if fault == "interrupted":
            raise RuntimeError("after durable dispatch")
        return git_commit_with_retry(*args, **kwargs)

    base = harness.head if fault == "base" else harness.base
    harness.github.get_pull_request_metadata_strict.side_effect = lambda *_: metadata(git(remote, "rev-parse", "feature"), base)
    engine = AutomationEngine(harness.github, AutomationConfig())
    engine.local_job_store = store
    engine.implementation_slots = slots
    engine.invalidations = DurableInvalidationQueue(tmp_path / "wake.sqlite3")
    handoff = LocalPRRepairHandoff(job_id, "owner/repo", 17, RepairKind.CI_FAILURE, harness.head, harness.base, job.implementation_execution_id)
    result = CandidateProcessingResult("pr", 17, repair_result=PRRepairResult(RepairDisposition.DEFERRED, local_handoff=handoff))
    with ThreadPoolExecutor(max_workers=1) as pool, patch.object(engine.invalidations, "invalidate_with_transition", wraps=engine.invalidations.invalidate_with_transition) as wake:
        if fault == "resume":
            # Interleave a separate store while the preparation is still unconsumed.
            contender = LocalJobStore(store.path)
            entered = Event()
            read = contender.get
            authorize = store.authorize_ci_commit_dispatch
            attempts = []

            def signal_read(target):
                current = read(target)
                entered.set()
                return current

            def race(*args):
                other = PRRepairJobFinalizer(contender, observe, lambda *_: False)
                attempts.append(pool.submit(other.finalize, job_id))
                assert entered.wait(5)
                assert contender.get_effect_strict(*key, "commit") == prepared
                assert not attempts[0].done() and commands.read_text() == ""
                return authorize(*args)

            monkeypatch.setattr(contender, "get", signal_read)
            monkeypatch.setattr(store, "authorize_ci_commit_dispatch", race)

        with patch("auto_coder.pr_repair_finalizer.git_commit_with_retry", side_effect=enter_during_dispatch):
            engine._complete_explicit_local_pr_repair("owner/repo", result)
        repeated = PRRepairJobFinalizer(LocalJobStore(store.path), observe, lambda *_: False).finalize(job_id)
        if fault == "resume":
            assert len(attempts) == 1
            assert attempts[0].result(timeout=5) == repeated
            assert repeated.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert harness.editor_calls == 1
    assert store.get_execution_result_artifact(*key).artifact_id == job.result_reference
    published = fault in {"resume", "lost_receipt"}
    assert len(competing) == int(published or fault in {"interrupted", "hook"})
    if competing:
        assert competing[0].disposition is PRRepairPublicationDisposition.PENDING
        assert "active sender" in competing[0].diagnostic
    assert wake.call_count == int(published)
    if published:
        assert commands.read_text().splitlines() == ["commit", "push"]
        assert result.repair_result.disposition is RepairDisposition.APPLIED
        candidate = result.repair_result.resulting_head
        assert lost == ([candidate] if fault == "lost_receipt" else [])
        assert git(workspace, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature") == repeated.candidate_sha == candidate
        assert git(remote, "show", "-s", "--format=%P", candidate) == harness.head
        assert git(remote, "show", "feature:feature.txt") == "repaired"
        for effect in ("commit", "push", "ci_wake"):
            receipt = store.get_effect_strict(*key, effect)
            assert receipt.state == "completed" and candidate in receipt.evidence
    else:
        assert commands.read_text().splitlines() == (["commit"] if fault == "hook" else [])
        assert git(remote, "rev-parse", "feature") == harness.head
        assert store.get_effect_strict(*key, "ci_wake") is None
        assert (store.get_effect_strict(*key, "commit") != prepared) == (fault in {"interrupted", "hook"})
