"""Joined durable local PR repair lifecycle regressions for Issue #2562.

These tests deliberately control only GitHub observations and the editing
transport. Admission, SQLite claims, the runner, immutable artifact producer,
Git commit/push finalizer, and wake/settlement transitions are production code.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_observation import CIConclusion
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from auto_coder.github_pending_work import PendingWorkStore
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.local_job_handoff import LocalJobKind, LocalJobState, LocalJobStore
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.local_pr_repair_recovery import LOCAL_PR_REPAIR_FINALIZATION_EFFECT, LocalPRRepairFinalizationHandler, rediscover_pr_repair_finalizations
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters
from auto_coder.pr_processor import ClaimedReviewThreadGateState
from auto_coder.pr_repair_finalizer import PRRepairJobFinalizer, PRRepairPublicationDisposition, PRRepairTargetObservation
from auto_coder.pr_repair_workspace import PRRepairWorkspaceProducer
from auto_coder.util.gh_cache import ReviewThread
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


def test_conflict_public_origin_runs_real_merge_artifact_and_exact_h2_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _use_real_commands,
) -> None:
    from auto_coder import pr_processor
    from auto_coder.pr_processor import _start_mergeability_remediation

    root, head, base = history(tmp_path)
    remote = tmp_path / "origin.git"
    unrelated_head = conflict_git(root, "rev-parse", "HEAD").stdout.strip()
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
    assert job is not None and job.kind is LocalJobKind.PR_MERGE_CONFLICT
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
        assert runner.poll() == 1
        wait_until(lambda: runner.active_count() == 0)

    wakes: list[str] = []
    invalidation_path = tmp_path / "invalidations.sqlite3"
    invalidations = DurableInvalidationQueue(invalidation_path)
    retained = store.get(job.job_id)
    assert retained is not None
    git(Path(retained.workspace_path), "config", "user.email", "test@example.com")
    git(Path(retained.workspace_path), "config", "user.name", "Test")
    publication = PRRepairJobFinalizer(
        store,
        _remote_observer(remote, base),
        lambda repository, number, h2: not wakes.append(h2) and invalidations.invalidate(EntityIdentity(repository, "pr", number)),
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    ).finalize(job.job_id)
    runner.close()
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
