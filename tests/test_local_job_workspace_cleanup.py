from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from multiprocessing import Event, Process
from pathlib import Path
from threading import Event as ThreadEvent
from threading import Thread
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from loguru import logger

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_job_finalizer import IssueJobFinalizer
from auto_coder.issue_job_workspace import IssueJobSource, IssueJobWorkspaceProducer
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore, WorkspaceReclamationPhase
from auto_coder.local_job_runner import process_owner
from auto_coder.local_job_workspace_cleanup import (
    DEFAULT_RETENTION_SECONDS,
    reclaim_finalized_workspaces,
    workspace_retention_seconds,
)
from auto_coder.muse_background_observation import MuseBackgroundObservation, MuseContinuationReadiness, MuseObservationBinding, persist_muse_observation
from auto_coder.pr_repair_finalizer import PRRepairJobFinalizer, PRRepairPublicationDisposition
from auto_coder.runtime_locks import ensure_lock_directory, file_lock
from auto_coder.specification_repository import (
    ResolvedRepositoryIdentity,
    ResolvedSpecificationPair,
    SpecificationPairStore,
    specification_pair_identity,
)
from auto_coder.workspace_ownership import MARKER, verify_ownership
from tests.issue_execution_support import adopt_issue

from .test_issue_job_finalizer import _completed_job, admitted_job, claim, git, repository
from .test_pr_repair_finalizer import completed_job as completed_pr_job
from .test_pr_repair_finalizer import observer
from .test_pr_repair_finalizer import repository as pr_repository


def _published(tmp_path: Path, number: int = 2583):
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, number)
    existing = {
        "number": number + 1000,
        "head": {"ref": checkpoint.work_branch, "repo": {"full_name": "owner/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
        "body": f"Closes #{number}",
    }
    observed = None

    def create(*_args) -> None:
        nonlocal observed
        observed = existing

    finalizer = IssueJobFinalizer(store, slots, lambda *_: observed, create, github=admitted_job("owner/repo", number).github)
    assert finalizer.finalize(checkpoint.job_id).disposition == "published"
    return store, checkpoint, finalizer


def _published_for_repository(store: LocalJobStore, tmp_path: Path, repository_name: str, number: int):
    owner, name = repository_name.split("/", 1)
    source_root = tmp_path / f"source-{owner}-{name}"
    source_root.mkdir()
    source, _ = repository(source_root)
    attempt = f"attempt-{number}"
    pair = ResolvedSpecificationPair(
        ResolvedRepositoryIdentity(repository_name, 1, "main"),
        ResolvedRepositoryIdentity(f"{owner}/specifications", 2, "main"),
        f"{owner}/specifications",
    )
    admitted = adopt_issue(repository_name, number, pair=pair)
    SpecificationPairStore().bind(number, attempt, pair)
    offer = LocalJobOffer(
        LocalJobKind.ISSUE_IMPLEMENTATION,
        repository_name,
        number,
        attempt,
        "codex",
        f"prompt-{number}",
        specification_repository=f"{owner}/specifications",
        specification_branch="main",
        specification_pair_identity=specification_pair_identity(pair),
        adopted_specification_id=admitted.adoption.adoption_id,
    )
    identity = IssueAttemptIdentity(owner, name, number, attempt)
    guard = IssueDispatchGuard()
    assert guard.reserve(identity, CandidateHandoff("codex", "local")).admitted
    admitted.provider(attempt)
    assert store.offer_issue(offer, identity, guard) is not None
    acquired = store.claim(offer.job_id)
    assert acquired is not None and acquired.acquired
    slots = ImplementationSlotRepository(repository_name, 1, tmp_path / f"slots-{owner}-{name}.json", tmp_path / f"retired-{owner}-{name}.json")
    assert slots.reserve_new(ImplementationOwner("issue", number))

    def edit(workspace: Path, _prompt: str) -> str:
        git(workspace, "config", "user.email", "test@example.com")
        git(workspace, "config", "user.name", "Test")
        (workspace / "result.txt").write_text("implemented\n", encoding="utf-8")
        return "ACTION_SUMMARY: implemented"

    checkpoint = IssueJobWorkspaceProducer(store, tmp_path / "workspaces", slots).execute(
        acquired,
        IssueJobSource(repository_name, source, "main", f"issue-{number}"),
        edit,
    )
    existing = {
        "number": number + 1000,
        "head": {"ref": checkpoint.work_branch, "repo": {"full_name": repository_name}},
        "base": {"ref": "main", "repo": {"full_name": repository_name}},
        "body": f"Closes #{number}",
    }
    observed = None

    def create(*_args) -> None:
        nonlocal observed
        observed = existing

    result = IssueJobFinalizer(store, slots, lambda *_: observed, create, github=admitted.github).finalize(checkpoint.job_id)
    assert result.disposition == "published"
    return checkpoint


def _record_settled_observation(store, record, workspace: Path, executor: str) -> None:
    observation = MuseBackgroundObservation(
        MuseObservationBinding(record.backend_name, "session", record.execution_incarnation, record.upstream_attempt, workspace),
        "turn",
        "completed",
        readiness=MuseContinuationReadiness.CONTROLLER_READY,
    )
    assert persist_muse_observation(store, record.job_id, executor, observation)


def test_startup_reclamation_failure_does_not_block_reconciliation(tmp_path: Path, monkeypatch) -> None:
    engine = AutomationEngine(MagicMock(), AutomationConfig())
    engine._pr_local_job_runner = None
    slots = MagicMock()
    monkeypatch.setattr(engine, "_get_implementation_slots", lambda _repo: slots)
    monkeypatch.setattr(engine, "_resume_local_issue_publications", lambda *_: None)
    engine.local_job_store = LocalJobStore(tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(engine, "_reconcile_open_github_entities", AsyncMock())
    monkeypatch.setattr(engine, "_recover_issue_review_reruns", MagicMock())
    recover = MagicMock()
    monkeypatch.setattr("auto_coder.automation_engine.recover_obligations_at_startup", recover)

    def fail_cleanup(*_args):
        raise OSError("cleanup unavailable")

    monkeypatch.setattr("auto_coder.local_job_workspace_cleanup.reclaim_finalized_workspaces", fail_cleanup)
    errors = []
    sink = logger.add(lambda message: errors.append(str(message)), level="ERROR")
    try:
        asyncio.run(engine._attempt_startup_reconciliation("owner/repo"))
    finally:
        logger.remove(sink)

    recover.assert_called_once_with(slots)
    engine._reconcile_open_github_entities.assert_awaited_once_with("owner/repo")
    engine._recover_issue_review_reruns.assert_not_called()
    assert any("Startup local job workspace reclamation failed" in message and "cleanup unavailable" in message for message in errors)


def test_producer_reclamation_is_provider_neutral_and_failure_is_hourly(tmp_path: Path, monkeypatch, _use_real_commands) -> None:
    """The production producer owns cleanup independently of remote task listing."""
    store, finalized, _ = _published(tmp_path, 2892)
    other_repository = _published_for_repository(store, tmp_path, "other/repo", 3892)
    live_source_root = tmp_path / "live-source"
    live_source_root.mkdir()
    source, _ = repository(live_source_root)
    live_claim = claim(store, 2893)
    live_workspace, _, _ = IssueJobWorkspaceProducer(store, tmp_path / "workspaces")._prepare(
        live_claim,
        IssueJobSource("owner/repo", source, "main", "issue-2893"),
    )

    engine = AutomationEngine(MagicMock(), AutomationConfig())
    engine._next_local_job_workspace_reclamation = 0.0
    monkeypatch.setattr(engine, "_check_and_handle_closed_branch", lambda *_: True)
    monkeypatch.setattr("auto_coder.automation_engine.check_for_updates_and_restart", lambda: update_checks.append("update"))

    store_reads = 0

    def temporarily_unavailable_store():
        nonlocal store_reads
        store_reads += 1
        if store_reads == 1:
            raise OSError("temporary local job store failure")
        return store

    monkeypatch.setattr(engine, "_get_local_job_store", temporarily_unavailable_store)

    real_reclaim = reclaim_finalized_workspaces
    cleanup_calls = []

    def scoped_reclaim(local_store, repository_name):
        cleanup_calls.append((local_store, repository_name))
        return real_reclaim(local_store, repository_name, retention_seconds=0, issue_root=tmp_path / "workspaces")

    monkeypatch.setattr("auto_coder.local_job_workspace_cleanup.reclaim_finalized_workspaces", scoped_reclaim)
    update_checks = []
    sleeps = 0

    async def sleep_or_wake(_seconds: float) -> bool:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            # An early PR wake must not immediately retry the failed cleanup.
            return True
        if sleeps == 2:
            # Advance to the next normal maintenance opportunity.
            engine._next_local_job_workspace_reclamation = 0.0
            return False
        raise KeyboardInterrupt("producer test complete")

    monkeypatch.setattr(engine, "_sleep_or_wake", sleep_or_wake)

    errors = []
    sink = logger.add(lambda message: errors.append(str(message)), level="ERROR")
    try:
        with pytest.raises(KeyboardInterrupt, match="producer test complete"):
            asyncio.run(engine._producer_loop("owner/repo"))
    finally:
        logger.remove(sink)

    assert store_reads == 2
    assert cleanup_calls == [(store, "owner/repo")]
    assert len(update_checks) == 3
    assert any("Local job workspace reclamation failed" in message and "temporary local job store failure" in message for message in errors)
    assert not finalized.workspace.parent.exists()
    assert live_workspace.parent.is_dir()
    assert other_repository.workspace.parent.is_dir()


def test_issue_producer_binds_external_ownership_evidence(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _ = _published(tmp_path)
    record = store.get(checkpoint.job_id)
    assert record is not None
    anchor = LocalJobStore(store.path).workspace_ownership_anchor(record)
    target = checkpoint.workspace.parent
    assert anchor and Path(anchor).is_file()
    assert verify_ownership(target, anchor, record.job_id, record.execution_incarnation)
    old = target.with_name("old-incarnation")
    target.rename(old)
    target.mkdir()
    shutil.copy2(old / MARKER, target / MARKER)
    (target / "unrelated").write_text("retain", encoding="utf-8")
    result = reclaim_finalized_workspaces(store, now=10, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert result[0].decision == "retained"
    assert (target / "unrelated").read_text(encoding="utf-8") == "retain"


def test_cleanup_refuses_provider_runtime_and_configured_credential_root(tmp_path: Path, monkeypatch, _use_real_commands) -> None:
    store, checkpoint, _ = _published(tmp_path)
    target = checkpoint.workspace.parent
    credential = target / "provider-runtime" / "home" / "auth.json"
    credential.parent.mkdir(parents=True)
    credential.write_text("preserve", encoding="utf-8")
    result = reclaim_finalized_workspaces(store, now=1, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert result[0].decision == "retained"
    assert credential.read_text(encoding="utf-8") == "preserve"
    shutil.rmtree(target / "provider-runtime")
    monkeypatch.setenv("CODEX_HOME", str(checkpoint.workspace / "credentials"))
    result = reclaim_finalized_workspaces(store, now=2, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert result[0].decision == "retained"
    assert checkpoint.workspace.is_dir()


@pytest.mark.parametrize("outcome", [InvocationOutcome.FAILED, InvocationOutcome.INTERRUPTED])
def test_terminated_producer_workspace_requires_source_and_reclaims(tmp_path: Path, outcome: InvocationOutcome, _use_real_commands) -> None:
    source, _ = repository(tmp_path)
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    acquired = claim(store, 871)
    with store._connect() as connection:
        connection.execute("UPDATE local_jobs SET runner_owner='executor' WHERE job_id=?", (acquired.record.job_id,))
    record = store.get(acquired.record.job_id)
    assert record is not None
    acquired = LocalJobClaim(record, True)
    producer = IssueJobWorkspaceProducer(store, tmp_path / "workspaces")
    workspace, _, _ = producer._prepare(acquired, IssueJobSource("owner/repo", source, "main", "issue-871"))
    assert store.bind_continuation(acquired, "session", "executor") is not None
    provider = workspace.parent / "provider"
    provider.mkdir()
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    owner = process_owner(process.pid)
    assert store.bind_continuation_writer(record.job_id, "executor", provider, owner)
    _record_settled_observation(store, record, workspace, "executor")
    artifact = store.persist_result_artifact(acquired, outcome, "provider failed", executor_token="executor")
    assert artifact is not None and store.record_result(acquired, outcome, artifact.artifact_id, executor_token="executor")
    recorded = store.get(record.job_id)
    continuation = store.get_continuation(record.job_id)
    assert recorded is not None and continuation is not None
    assert store.confirm_unsuccessful_continuation(recorded, continuation)
    assert store.recover_downstream_pending(recorded, executor_token="executor")
    assert store.settle(acquired)
    try:
        live = reclaim_finalized_workspaces(store, now=0, retention_seconds=0, issue_root=tmp_path / "workspaces")
        assert live[0].decision == "retained" and workspace.is_dir()
    finally:
        process.kill()
        process.wait(timeout=5)
    original_target = workspace.parent
    old_target = original_target.with_name("moved-original")
    original_inode = original_target.stat().st_ino
    original_target.rename(old_target)
    workspace.mkdir(parents=True)
    shutil.copy2(old_target / MARKER, original_target / MARKER)
    (workspace / "foreign").write_text("keep", encoding="utf-8")
    with store._connect() as connection:
        connection.execute("UPDATE local_jobs SET workspace_inode=? WHERE job_id=?", (original_target.stat().st_ino, record.job_id))
    refused = reclaim_finalized_workspaces(store, now=0, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert refused[0].decision == "retained"
    assert (workspace / "foreign").read_text(encoding="utf-8") == "keep"
    shutil.rmtree(original_target)
    old_target.rename(original_target)
    with store._connect() as connection:
        connection.execute("UPDATE local_jobs SET workspace_inode=? WHERE job_id=?", (original_inode, record.job_id))
    entered, release_lock = Event(), Event()
    holder = Process(target=_hold_workspace_lock, args=(str(store.path), record.job_id, entered, release_lock))
    holder.start()
    assert entered.wait(5)
    decisions = []
    cleaner = Thread(target=lambda: decisions.extend(reclaim_finalized_workspaces(store, now=0, retention_seconds=100, issue_root=tmp_path / "workspaces")))
    cleaner.start()
    time.sleep(0.1)
    assert cleaner.is_alive() and workspace.is_dir()
    release_lock.set()
    cleaner.join(5)
    holder.join(5)
    assert not cleaner.is_alive() and holder.exitcode == 0
    assert decisions[0].decision == "retained"
    alternates = source / ".git" / "objects" / "info" / "alternates"
    alternates.write_text(str(workspace / ".git" / "objects") + "\n", encoding="utf-8")
    refused = reclaim_finalized_workspaces(store, now=1, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert refused[0].decision == "retained" and workspace.is_dir()
    alternates.unlink()
    source_objects = source / ".git" / "objects"
    retained_objects = source_objects.with_name("objects-retained")
    source_objects.rename(retained_objects)
    source_objects.symlink_to(workspace / ".git" / "objects", target_is_directory=True)
    refused = reclaim_finalized_workspaces(store, now=1, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert refused[0].decision == "retained" and workspace.is_dir()
    source_objects.unlink()
    retained_objects.rename(source_objects)
    object_link = source_objects / "info" / "foreign-link"
    object_link.symlink_to(workspace / ".git" / "objects", target_is_directory=True)
    refused = reclaim_finalized_workspaces(store, now=1, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert refused[0].decision == "retained" and workspace.is_dir()
    object_link.unlink()
    renamed = source.with_name("source-away")
    source.rename(renamed)
    result = reclaim_finalized_workspaces(store, now=1, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert result[0].decision == "retained" and workspace.is_dir()
    renamed.rename(source)
    if outcome is InvocationOutcome.FAILED:
        original_rmtree = shutil.rmtree

        def interrupted_removal(path, *args, **kwargs):
            original_rmtree(path, *args, **kwargs)
            raise OSError("simulated crash after removing a child")

        with patch("auto_coder.local_job_workspace_cleanup.shutil.rmtree", side_effect=interrupted_removal):
            interrupted = reclaim_finalized_workspaces(store, now=2, retention_seconds=0, issue_root=tmp_path / "workspaces")
        assert interrupted[0].decision == "failed"
        assert (workspace.parent / MARKER).is_file()
        release = store.get_workspace_reclamation(record.job_id, record.execution_incarnation)
        assert release is not None and release.phase is WorkspaceReclamationPhase.DELETING
    else:

        def interrupted_after_marker(target: Path, *_args) -> None:
            (target / MARKER).unlink()
            raise OSError("simulated crash after marker removal")

        with patch("auto_coder.local_job_workspace_cleanup._remove_owned_workspace", side_effect=interrupted_after_marker):
            interrupted = reclaim_finalized_workspaces(store, now=2, retention_seconds=0, issue_root=tmp_path / "workspaces")
        assert interrupted[0].decision == "failed"
        (workspace / "foreign-after-crash").write_text("keep", encoding="utf-8")
        refused = reclaim_finalized_workspaces(LocalJobStore(store.path), now=2, retention_seconds=0, issue_root=tmp_path / "workspaces")
        assert refused[0].decision == "retained"
        assert (workspace / "foreign-after-crash").read_text(encoding="utf-8") == "keep"
        return
    result = reclaim_finalized_workspaces(LocalJobStore(store.path), now=2, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert result[0].decision == "reclaimed"
    assert not workspace.parent.exists()
    assert store.get_result_artifact(artifact.artifact_id) is not None


def test_superseded_issue_reclaims_only_with_exact_retry_receipt(tmp_path: Path, _use_real_commands) -> None:
    source, _ = repository(tmp_path)
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    acquired = claim(store, 872)
    producer = IssueJobWorkspaceProducer(store, tmp_path / "workspaces")
    workspace, _, _ = producer._prepare(acquired, IssueJobSource("owner/repo", source, "main", "issue-872"))
    assert store.mark_provider_entered(acquired)
    assert store.bind_continuation(acquired, "session", "executor") is not None
    provider = workspace.parent / "provider"
    provider.mkdir()
    process = subprocess.Popen(["sleep", "0.01"], start_new_session=True)
    owner = process_owner(process.pid)
    process.wait(timeout=5)
    assert store.bind_continuation_writer(acquired.record.job_id, "executor", provider, owner)
    _record_settled_observation(store, acquired.record, workspace, "executor")
    job = store.get(acquired.record.job_id)
    continuation = store.get_continuation(acquired.record.job_id)
    assert job is not None and continuation is not None
    assert store.supersede_stopped_issue_for_retry(job, continuation, "request-872")
    result = reclaim_finalized_workspaces(LocalJobStore(store.path), now=1, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert result[0].decision == "reclaimed"
    assert not workspace.parent.exists()
    assert store.get_effect(job.job_id, job.execution_incarnation, "explicit-retry-supersession").evidence == "request-872"


def _hold_workspace_lock(store_path: str, job_id: str, entered: Event, release: Event) -> None:
    store = LocalJobStore(Path(store_path))
    record = store.get(job_id)
    assert record is not None
    from auto_coder.local_job_workspace_cleanup import workspace_reclamation_lock

    lock = workspace_reclamation_lock(store, record)
    ensure_lock_directory(lock)
    with file_lock(lock):
        entered.set()
        assert release.wait(10)


def _published_muse_job(tmp_path: Path, number: int, *, live_writer: bool = False):
    source, _head = repository(tmp_path)
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    admitted = adopt_issue("owner/repo", number)
    acquired = claim(
        store,
        number,
        admitted_issue=admitted,
        specification_repository="owner/specifications",
        specification_branch="main",
    )
    with store._connect() as connection:
        connection.execute("UPDATE local_jobs SET runner_owner='executor' WHERE job_id=?", (acquired.record.job_id,))
    record = store.get(acquired.record.job_id)
    assert record is not None
    acquired = LocalJobClaim(record, True)
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json", tmp_path / "retired.json")
    assert slots.reserve_new(ImplementationOwner("issue", number))
    producer = IssueJobWorkspaceProducer(store, tmp_path / "workspaces", slots)

    def edit(workspace: Path, _prompt: str) -> str:
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=workspace, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=workspace, check=True)
        (workspace / "value.txt").write_text("muse result\n", encoding="utf-8")
        return "ACTION_SUMMARY: completed by Muse"

    checkpoint = producer.execute(acquired, IssueJobSource("owner/repo", source, "main", f"issue-{number}"), edit, checkpoint_result=False)
    assert store.bind_continuation(acquired, f"session-{number}", "executor") is not None
    provider = checkpoint.workspace.parent / "muse-A"
    provider.mkdir()
    process = subprocess.Popen(["sleep", "60" if live_writer else "0.01"], start_new_session=True)
    owner = process_owner(process.pid)
    if not live_writer:
        process.wait(timeout=5)
    assert store.bind_continuation_writer(checkpoint.job_id, "executor", provider, owner)
    assert store.record_candidate_output(checkpoint.job_id, "executor", 0, checkpoint.output)
    assert store.confirm_final_output(checkpoint.job_id, "executor", 0)
    artifact = store.persist_result_artifact(acquired, InvocationOutcome.COMPLETED, checkpoint.result_reference, executor_token="executor")
    assert artifact is not None
    assert store.record_result(acquired, InvocationOutcome.COMPLETED, artifact.artifact_id, executor_token="executor")
    existing = {
        "number": 92,
        "head": {"ref": checkpoint.work_branch, "repo": {"full_name": "owner/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
        "body": f"Closes #{number}",
    }
    observed = None

    def create(*_args) -> None:
        nonlocal observed
        observed = existing

    finalizer = IssueJobFinalizer(store, slots, lambda *_: observed, create, github=admitted.github)
    assert finalizer.finalize(checkpoint.job_id).disposition == "published"
    return store, checkpoint, process


def test_positive_release_uses_first_release_time_and_replays_after_deletion(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, finalizer = _published(tmp_path)
    root = tmp_path / "workspaces"

    first = reclaim_finalized_workspaces(store, now=100.0, retention_seconds=10.0, issue_root=root)
    assert first[0].decision == "retained"
    release = store.get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation)
    assert release is not None
    assert release.first_release_at == 100.0
    assert release.phase is WorkspaceReclamationPhase.RELEASED

    second = reclaim_finalized_workspaces(store, now=105.0, retention_seconds=0.0, issue_root=root)
    assert second[0].decision == "reclaimed"
    assert not checkpoint.workspace.parent.exists()
    assert finalizer.finalize(checkpoint.job_id).disposition == "published"
    reopened = store.__class__(store.path).get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation)
    assert reopened is not None and reopened.phase is WorkspaceReclamationPhase.DELETED
    assert reopened.first_release_at == 100.0


def test_replaced_incarnation_is_never_deleted(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    root = tmp_path / "workspaces"
    assert reclaim_finalized_workspaces(store, now=1.0, retention_seconds=10.0, issue_root=root)[0].decision == "retained"
    shutil.rmtree(checkpoint.workspace.parent)
    checkpoint.workspace.parent.mkdir(parents=True)
    marker = checkpoint.workspace.parent / "unrelated.txt"
    marker.write_text("keep", encoding="utf-8")

    result = reclaim_finalized_workspaces(store, now=20.0, retention_seconds=10.0, issue_root=root)

    assert result[0].decision == "retained"
    assert marker.read_text(encoding="utf-8") == "keep"


def test_replacement_before_first_release_scan_is_never_adopted(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    bound = store.get(checkpoint.job_id)
    assert bound is not None and bound.workspace_device > 0 and bound.workspace_inode > 0
    shutil.rmtree(checkpoint.workspace.parent)
    checkpoint.workspace.mkdir(parents=True)
    marker = checkpoint.workspace / "important.txt"
    marker.write_text("unrelated replacement", encoding="utf-8")

    immediate = reclaim_finalized_workspaces(LocalJobStore(store.path), now=1, retention_seconds=0, issue_root=tmp_path / "workspaces")
    later = reclaim_finalized_workspaces(LocalJobStore(store.path), now=100000, retention_seconds=86400, issue_root=tmp_path / "workspaces")

    assert immediate[0].decision == later[0].decision == "retained"
    assert "physical identity" in immediate[0].reason
    assert store.get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation) is None
    assert marker.read_text(encoding="utf-8") == "unrelated replacement"


def test_finalized_release_survives_filesystem_device_renumbering(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    root = tmp_path / "workspaces"
    renumbered = checkpoint.workspace.parent.stat().st_dev + 2
    # A reboot can renumber the block device while the inode stays the same.
    with store._connect() as connection:
        connection.execute("UPDATE local_jobs SET workspace_device=? WHERE job_id=?", (renumbered, checkpoint.job_id))

    first = reclaim_finalized_workspaces(LocalJobStore(store.path), now=1.0, retention_seconds=10.0, issue_root=root)
    assert [(item.decision, item.reason) for item in first] == [("retained", "retention period has not elapsed")]
    release = store.get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation)
    assert release is not None and release.device == checkpoint.workspace.parent.stat().st_dev

    with store._connect() as connection:
        connection.execute("UPDATE local_job_workspace_reclamations SET device=? WHERE job_id=?", (renumbered, checkpoint.job_id))
    second = reclaim_finalized_workspaces(LocalJobStore(store.path), now=20.0, retention_seconds=10.0, issue_root=root)

    assert [(item.decision, item.reason) for item in second] == [("reclaimed", "positive release expired")]
    assert not checkpoint.workspace.parent.exists()


def test_unproven_or_external_workspace_is_retained(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    original = checkpoint.workspace.parent
    shutil.rmtree(original)
    original.symlink_to(external, target_is_directory=True)

    result = reclaim_finalized_workspaces(store, now=10.0, retention_seconds=0.0, issue_root=tmp_path / "workspaces")

    assert result[0].decision == "retained"
    assert external.exists()


def test_released_workspace_rejects_symlinked_job_ancestor(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    root = tmp_path / "workspaces"
    assert reclaim_finalized_workspaces(store, now=1, retention_seconds=10, issue_root=root)[0].decision == "retained"
    job_directory = checkpoint.workspace.parent.parent
    external_parent = tmp_path / "external"
    external_parent.mkdir()
    moved_job = external_parent / "moved-job"
    shutil.move(str(job_directory), moved_job)
    job_directory.symlink_to(moved_job, target_is_directory=True)
    marker = moved_job / checkpoint.execution_incarnation / "repository" / "important.txt"
    marker.write_text("preserve external target", encoding="utf-8")

    result = reclaim_finalized_workspaces(LocalJobStore(store.path), now=20, retention_seconds=10, issue_root=root)

    assert result[0].decision == "retained"
    assert marker.read_text(encoding="utf-8") == "preserve external target"
    release = store.get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation)
    assert release is not None and release.phase is WorkspaceReclamationPhase.RELEASED


def test_retention_configuration(monkeypatch) -> None:
    monkeypatch.setenv("AUTO_CODER_JOB_WORKSPACE_RETENTION_SECONDS", "0")
    assert workspace_retention_seconds() == 0
    monkeypatch.setenv("AUTO_CODER_JOB_WORKSPACE_RETENTION_SECONDS", "nan")
    assert workspace_retention_seconds() == DEFAULT_RETENTION_SECONDS
    monkeypatch.setenv("AUTO_CODER_JOB_WORKSPACE_RETENTION_SECONDS", "-1")
    assert workspace_retention_seconds() == DEFAULT_RETENTION_SECONDS


@pytest.mark.usefixtures("repair_controller_identity")
def test_pr_positive_cleanup_and_receipt_only_replay(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = pr_repository(tmp_path)
    store, claim_record, prepared, _artifact = completed_pr_job(tmp_path, source, head, base)
    wakes = 0

    def wake(*_args) -> bool:
        nonlocal wakes
        wakes += 1
        return True

    finalizer = PRRepairJobFinalizer(store, observer(remote, base), wake)
    published = finalizer.finalize(claim_record.record.job_id)
    assert published.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert wakes == 1

    result = reclaim_finalized_workspaces(store, retention_seconds=0, pr_root=tmp_path / "workspaces-7")

    assert result[0].decision == "reclaimed"
    assert not prepared.workspace.parent.exists()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("receipt-only replay must not touch GitHub, Git, or CI wake")

    replay = PRRepairJobFinalizer(LocalJobStore(store.path), forbidden, forbidden)
    with patch.object(replay, "_git", side_effect=forbidden):
        repeated = replay.finalize(claim_record.record.job_id)
    assert repeated.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert repeated.candidate_sha == published.candidate_sha
    assert wakes == 1


def test_existing_success_receipts_are_adopted_but_unproven_backlog_is_retained(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    assert store.get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation) is None

    adopted = reclaim_finalized_workspaces(store, now=50, retention_seconds=100, issue_root=tmp_path / "workspaces")

    assert adopted[0].decision == "retained"
    release = LocalJobStore(store.path).get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation)
    assert release is not None and release.first_release_at == 50

    with store._connect() as connection:
        connection.execute(
            "DELETE FROM local_job_effects WHERE job_id=? AND execution_incarnation=? AND name='association'",
            (checkpoint.job_id, checkpoint.execution_incarnation),
        )
        connection.execute(
            "DELETE FROM local_job_workspace_reclamations WHERE job_id=? AND execution_incarnation=?",
            (checkpoint.job_id, checkpoint.execution_incarnation),
        )
    unproven = reclaim_finalized_workspaces(store, now=1000, retention_seconds=0, issue_root=tmp_path / "workspaces")
    assert unproven[0].decision == "retained"
    assert checkpoint.workspace.exists()


def test_active_completed_workspace_is_preserved_at_zero_retention(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, _slots, checkpoint = _completed_job(tmp_path)
    retained = store.get(checkpoint.job_id)
    assert retained is not None and retained.state is LocalJobState.RESULT_RECORDED

    assert reclaim_finalized_workspaces(store, retention_seconds=0, issue_root=tmp_path / "workspaces") == ()
    assert checkpoint.workspace.exists()


def test_final_confirmed_muse_requires_every_sibling_to_be_attributed(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _process = _published_muse_job(tmp_path, 2584)
    unknown = checkpoint.workspace.parent / "muse-B"
    unknown.mkdir()
    (unknown / "partial.txt").write_text("unattributed work", encoding="utf-8")

    retained = reclaim_finalized_workspaces(store, retention_seconds=0, issue_root=tmp_path / "workspaces")

    assert retained[0].decision == "retained"
    assert unknown.joinpath("partial.txt").read_text(encoding="utf-8") == "unattributed work"


def test_final_confirmed_muse_with_only_settled_attributed_root_is_reclaimed(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _process = _published_muse_job(tmp_path, 2585)

    reclaimed = reclaim_finalized_workspaces(store, retention_seconds=0, issue_root=tmp_path / "workspaces")

    assert reclaimed[0].decision == "reclaimed"
    assert not checkpoint.workspace.parent.exists()


def test_final_confirmed_muse_with_live_writer_is_retained(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, process = _published_muse_job(tmp_path, 2586, live_writer=True)
    try:
        retained = reclaim_finalized_workspaces(store, retention_seconds=0, issue_root=tmp_path / "workspaces")
        assert retained[0].decision == "retained"
        assert checkpoint.workspace.exists()
    finally:
        process.kill()
        process.wait(timeout=5)


def test_final_confirmed_muse_with_unknown_writer_is_retained(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _process = _published_muse_job(tmp_path, 2587)
    assert store.bind_continuation_writer(checkpoint.job_id, "executor", checkpoint.workspace.parent / "muse-A", "ambiguous:unknown")

    retained = reclaim_finalized_workspaces(store, retention_seconds=0, issue_root=tmp_path / "workspaces")

    assert retained[0].decision == "retained"
    assert checkpoint.workspace.exists()


def test_released_muse_workspace_rechecks_new_unattributed_sibling(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _process = _published_muse_job(tmp_path, 2588)
    assert reclaim_finalized_workspaces(store, now=1, retention_seconds=10, issue_root=tmp_path / "workspaces")[0].decision == "retained"
    sibling = checkpoint.workspace.parent / "muse-B"
    sibling.mkdir()
    marker = sibling / "partial.txt"
    marker.write_text("new unattributed work", encoding="utf-8")

    result = reclaim_finalized_workspaces(LocalJobStore(store.path), now=20, retention_seconds=10, issue_root=tmp_path / "workspaces")

    assert result[0].decision == "retained"
    assert marker.read_text(encoding="utf-8") == "new unattributed work"


def test_released_muse_workspace_rechecks_live_writer(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _process = _published_muse_job(tmp_path, 2589)
    assert reclaim_finalized_workspaces(store, now=1, retention_seconds=10, issue_root=tmp_path / "workspaces")[0].decision == "retained"
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        assert store.bind_continuation_writer(checkpoint.job_id, "executor", checkpoint.workspace.parent / "muse-A", process_owner(process.pid))
        result = reclaim_finalized_workspaces(LocalJobStore(store.path), now=20, retention_seconds=10, issue_root=tmp_path / "workspaces")
        assert result[0].decision == "retained"
        assert checkpoint.workspace.exists()
    finally:
        process.kill()
        process.wait(timeout=5)


def test_two_process_finalizer_authority_window_excludes_cleanup(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    entered = Event()
    release = Event()
    holder = Process(target=_hold_workspace_lock, args=(str(store.path), checkpoint.job_id, entered, release))
    holder.start()
    assert entered.wait(5)
    results = []
    cleaner = Thread(target=lambda: results.extend(reclaim_finalized_workspaces(store, retention_seconds=0, issue_root=tmp_path / "workspaces")))
    cleaner.start()
    time.sleep(0.1)
    assert cleaner.is_alive()
    assert checkpoint.workspace.exists()
    release.set()
    cleaner.join(5)

    holder.join(5)
    assert holder.exitcode == 0
    assert not cleaner.is_alive()
    assert results[0].decision == "reclaimed"


def test_restart_resumes_deleting_after_partial_git_removal(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    root = tmp_path / "workspaces"
    assert reclaim_finalized_workspaces(store, now=1, retention_seconds=10, issue_root=root)[0].decision == "retained"
    release = store.get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation)
    assert release is not None
    assert store.transition_workspace_reclamation(release, WorkspaceReclamationPhase.RELEASED, WorkspaceReclamationPhase.DELETING)
    shutil.rmtree(checkpoint.workspace / ".git")

    resumed = reclaim_finalized_workspaces(LocalJobStore(store.path), now=20, retention_seconds=10, issue_root=root)

    assert resumed[0].decision == "reclaimed"
    assert not checkpoint.workspace.parent.exists()


def test_restart_checkpoints_deleted_after_target_is_already_absent(tmp_path: Path, _use_real_commands) -> None:
    store, checkpoint, _finalizer = _published(tmp_path)
    root = tmp_path / "workspaces"
    assert reclaim_finalized_workspaces(store, now=1, retention_seconds=10, issue_root=root)[0].decision == "retained"
    release = store.get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation)
    assert release is not None
    assert store.transition_workspace_reclamation(release, WorkspaceReclamationPhase.RELEASED, WorkspaceReclamationPhase.DELETING)
    shutil.rmtree(checkpoint.workspace.parent)

    reopened = LocalJobStore(store.path)
    resumed = reclaim_finalized_workspaces(reopened, now=20, retention_seconds=10, issue_root=root)

    assert resumed[0].decision == "reclaimed"
    deleted = reopened.get_workspace_reclamation(checkpoint.job_id, checkpoint.execution_incarnation)
    assert deleted is not None and deleted.phase is WorkspaceReclamationPhase.DELETED


def test_every_cleanup_decision_is_logged_once_with_exact_context(tmp_path: Path, monkeypatch, _use_real_commands) -> None:
    logs: list[str] = []
    sink = logger.add(lambda message: logs.append(str(message)), format="{message}")
    try:
        retained_root = tmp_path / "retained"
        retained_root.mkdir()
        retained_store, retained_checkpoint, _ = _published(retained_root, 2601)
        retained = reclaim_finalized_workspaces(retained_store, now=1, retention_seconds=10, issue_root=retained_root / "workspaces")[0]

        unproven_root = tmp_path / "unproven"
        unproven_root.mkdir()
        unproven_store, unproven_checkpoint, _ = _published(unproven_root, 2602)
        with unproven_store._connect() as connection:
            connection.execute(
                "DELETE FROM local_job_effects WHERE job_id=? AND execution_incarnation=? AND name='association'",
                (unproven_checkpoint.job_id, unproven_checkpoint.execution_incarnation),
            )
        unproven = reclaim_finalized_workspaces(unproven_store, retention_seconds=0, issue_root=unproven_root / "workspaces")[0]

        shutil.rmtree(retained_checkpoint.workspace.parent)
        retained_checkpoint.workspace.mkdir(parents=True)
        changed = reclaim_finalized_workspaces(retained_store, now=20, retention_seconds=10, issue_root=retained_root / "workspaces")[0]

        reclaimed_root = tmp_path / "reclaimed"
        reclaimed_root.mkdir()
        reclaimed_store, _reclaimed_checkpoint, _ = _published(reclaimed_root, 2603)
        reclaimed = reclaim_finalized_workspaces(reclaimed_store, retention_seconds=0, issue_root=reclaimed_root / "workspaces")[0]

        failed_root = tmp_path / "failed"
        failed_root.mkdir()
        failed_store, _failed_checkpoint, _ = _published(failed_root, 2604)
        monkeypatch.setattr("auto_coder.local_job_workspace_cleanup.shutil.rmtree", lambda _path: (_ for _ in ()).throw(OSError("forced removal failure")))
        failed = reclaim_finalized_workspaces(failed_store, retention_seconds=0, issue_root=failed_root / "workspaces")[0]
    finally:
        logger.remove(sink)

    for result in (retained, unproven, changed, reclaimed, failed):
        expected = f"Workspace cleanup decision={result.decision} job={result.job_id} path={result.path} reason={result.reason}"
        assert sum(expected in entry for entry in logs) == 1


def test_issue_replay_refreshes_settlement_before_checkout_after_cleanup(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 2701)
    existing = {
        "number": 101,
        "head": {"ref": checkpoint.work_branch, "repo": {"full_name": "owner/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
        "body": "Closes #2701",
    }
    stale_store = LocalJobStore(store.path)
    initial_read = ThreadEvent()
    resume = ThreadEvent()
    original_get = stale_store.get
    reads = 0

    def delayed_first_get(job_id: str):
        nonlocal reads
        record = original_get(job_id)
        reads += 1
        if reads == 1:
            initial_read.set()
            assert resume.wait(10)
        return record

    stale_store.get = delayed_first_get  # type: ignore[method-assign]

    def forbidden(*_args, **_kwargs):
        raise AssertionError("settled replay must not repeat publication")

    native = admitted_job("owner/repo", 2701).github
    replay_finalizer = IssueJobFinalizer(stale_store, slots, forbidden, forbidden, github=native)
    replay_results = []
    replay = Thread(target=lambda: replay_results.append(replay_finalizer.finalize(checkpoint.job_id)))
    replay.start()
    assert initial_read.wait(5)

    observed = None

    def create(*_args) -> None:
        nonlocal observed
        observed = existing

    published = IssueJobFinalizer(store, slots, lambda *_: observed, create, github=native).finalize(checkpoint.job_id)
    assert published.disposition == "published"
    assert reclaim_finalized_workspaces(store, retention_seconds=0, issue_root=tmp_path / "workspaces")[0].decision == "reclaimed"
    with patch("auto_coder.issue_job_finalizer.checkout_lock", side_effect=AssertionError("deleted checkout accessed")):
        resume.set()
        replay.join(5)

    assert not replay.is_alive()
    assert replay_results[0].disposition == "published"
    assert replay_results[0].pr_number == published.pr_number


@pytest.mark.parametrize("commit_state", [None, "completed"])
def test_issue_no_change_replay_rejects_missing_or_contradictory_commit_receipt(tmp_path, monkeypatch, _use_real_commands, commit_state):
    from tests.test_managed_no_change import Scenario

    env = Scenario(tmp_path, monkeypatch)
    env.accept_job(monkeypatch)
    finalizer = env.finalizer()
    delivered = finalizer.finalize(env.job.job_id)
    assert delivered.disposition == "no_change" and delivered.verification_id
    assert reclaim_finalized_workspaces(env.jobs, retention_seconds=0, issue_root=tmp_path / "workspaces")[0].decision == "reclaimed"
    with env.jobs._connect() as connection:
        identity = (env.job.job_id, env.job.execution_incarnation)
        if commit_state is None:
            connection.execute("DELETE FROM local_job_effects WHERE job_id=? AND execution_incarnation=? AND name='commit'", identity)
        else:
            connection.execute("UPDATE local_job_effects SET state=? WHERE job_id=? AND execution_incarnation=? AND name='commit'", (commit_state, *identity))
    with patch("auto_coder.issue_job_finalizer.checkout_lock", side_effect=AssertionError("Deleted workspace accessed")):
        replay = env.finalizer().finalize(env.job.job_id)
    assert replay.disposition == "pending" and "receipt" in replay.diagnostic


@pytest.mark.usefixtures("repair_controller_identity")
def test_pr_replay_refreshes_settlement_before_checkout_after_cleanup(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = pr_repository(tmp_path)
    slots = ImplementationSlotRepository("owner/repo", 3, tmp_path / "slots.json", tmp_path / "retired.json")
    owner = ImplementationOwner("pr", 7)
    unrelated_owner = ImplementationOwner("pr", 8)
    execution = slots.start_execution(owner)
    unrelated = slots.start_execution(unrelated_owner)
    assert execution is not None and unrelated is not None
    store, claim_record, prepared, _artifact = completed_pr_job(tmp_path, source, head, base, execution_id=execution)
    stale_store = LocalJobStore(store.path)
    initial_read = ThreadEvent()
    resume = ThreadEvent()
    original_get = stale_store.get
    reads = 0

    def delayed_first_get(job_id: str):
        nonlocal reads
        record = original_get(job_id)
        reads += 1
        if reads == 1:
            initial_read.set()
            assert resume.wait(10)
        return record

    stale_store.get = delayed_first_get  # type: ignore[method-assign]

    def forbidden(*_args, **_kwargs):
        raise AssertionError("settled replay must not perform external work")

    replay_finalizer = PRRepairJobFinalizer(
        stale_store,
        forbidden,
        forbidden,
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    )
    replay_results = []
    replay = Thread(target=lambda: replay_results.append(replay_finalizer.finalize(claim_record.record.job_id)))
    replay.start()
    assert initial_read.wait(5)

    wakes = 0

    def wake(*_args) -> bool:
        nonlocal wakes
        wakes += 1
        return True

    published = PRRepairJobFinalizer(
        store,
        observer(remote, base),
        wake,
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    ).finalize(claim_record.record.job_id)
    assert published.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert reclaim_finalized_workspaces(store, retention_seconds=0, pr_root=tmp_path / "workspaces-7")[0].decision == "reclaimed"
    with (
        patch("auto_coder.pr_repair_finalizer.checkout_lock", side_effect=AssertionError("deleted checkout accessed")),
        patch.object(replay_finalizer, "_git", side_effect=AssertionError("deleted Git state accessed")),
    ):
        resume.set()
        replay.join(5)

    assert not replay.is_alive()
    assert replay_results[0].disposition is PRRepairPublicationDisposition.PUBLISHED
    assert replay_results[0].candidate_sha == published.candidate_sha
    assert wakes == 1
    assert slots.active_execution_ids(owner) == ()
    assert owner in slots.active_owners()
    assert slots.active_execution_ids(unrelated_owner) == (unrelated,)
    assert not prepared.workspace.parent.exists()
