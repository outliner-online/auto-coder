from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.github_pending_work import PendingReason, PendingWorkPersistenceError, PendingWorkScheduler, PendingWorkStore
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.invocation_admission import InvocationAdmissionGate
from auto_coder.local_conflict_repair_job import LocalConflictRepairJobAdapter
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore, PRRepairAdmission
from auto_coder.local_job_runner import LocalJobRunner
from auto_coder.local_pr_repair_recovery import (
    LOCAL_PR_REPAIR_FINALIZATION_EFFECT,
    LOCAL_PR_REPAIR_FINALIZATION_STAGE,
    LocalPRRepairFinalizationHandler,
    rediscover_pr_repair_finalizations,
)
from auto_coder.local_review_repair import LocalReviewRepairStore
from auto_coder.pr_repair_finalizer import PRRepairJobFinalizer, PRRepairPublicationDisposition, PRRepairTargetObservation
from auto_coder.pr_repair_workspace import FileIdentity, PRRepairSource, PRRepairWorkspaceProducer

pytestmark = pytest.mark.usefixtures("repair_controller_identity")


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=path, check=True, capture_output=True, text=True).stdout.strip()


def repository(tmp_path: Path) -> tuple[Path, Path, str, str]:
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-b", "main")
    git(source, "config", "user.email", "test@example.com")
    git(source, "config", "user.name", "Test")
    (source / "shared.txt").write_text("base\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "base")
    base = git(source, "rev-parse", "HEAD")
    git(source, "switch", "-c", "feature")
    (source / "feature.txt").write_text("feature\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "feature")
    head = git(source, "rev-parse", "HEAD")
    remote = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", str(remote))
    git(source, "remote", "add", "origin", str(remote))
    git(source, "push", "origin", "main", "feature")
    return source, remote, head, base


def completed_job(
    tmp_path: Path,
    source: Path,
    head: str,
    base: str,
    *,
    kind: LocalJobKind = LocalJobKind.PR_CI_FAILURE,
    target: int = 7,
    edit: bool = True,
    write_result=None,
    execution_id: str = "",
    repo="owner/repo",
    ref="feature",
    adoption="",
    ledger=None,
    round_number=1,
):
    store = ledger or LocalJobStore(tmp_path / f"jobs-{target}.sqlite3")
    attempt = str(target) if round_number == 1 else f"{target}-{round_number}"
    offer = LocalJobOffer(kind, repo, target, f"attempt-{attempt}", "codex", "repair", execution_id, adopted_specification_id=adoption)
    admission = PRRepairAdmission(
        repo,
        ref,
        head,
        repo,
        "main",
        base,
        "ci_failure" if kind is LocalJobKind.PR_CI_FAILURE else "merge_conflict",
        f"evidence-{attempt}",
        f"upstream-{attempt}",
        ("checks / tests",) if kind is LocalJobKind.PR_CI_FAILURE else (),
        True,
        True,
        True,
        True,
        kind is LocalJobKind.PR_MERGE_CONFLICT,
        kind is LocalJobKind.PR_CI_FAILURE,
    )
    assert store.offer_pr_repair(offer, admission, LocalReviewRepairStore(tmp_path / f"review-{target}.sqlite3")) is not None
    claim = store.claim(offer.job_id, "runner")
    assert claim is not None and claim.acquired
    producer = PRRepairWorkspaceProducer(store, tmp_path / f"workspaces-{target}")
    prepared = producer.prepare(claim, PRRepairSource(source))
    git(prepared.workspace, "config", "user.email", "test@example.com")
    git(prepared.workspace, "config", "user.name", "Test")
    if kind is LocalJobKind.PR_MERGE_CONFLICT:
        assert not LocalConflictRepairJobAdapter._prepare_merge(prepared.workspace, base).conflicted
    elif write_result is not None:
        write_result(prepared.workspace)
    elif edit:
        (prepared.workspace / "feature.txt").write_text("repaired\n" * round_number)
    manifest = producer.capture_result(
        claim,
        prepared,
        InvocationOutcome.COMPLETED,
        "" if kind is LocalJobKind.PR_MERGE_CONFLICT else "ACTION_SUMMARY: repaired",
        completion_source="controller_verified_merge" if kind is LocalJobKind.PR_MERGE_CONFLICT else "model",
    )
    artifact = store.persist_result_artifact(claim, InvocationOutcome.COMPLETED, manifest.to_json(), executor_token="runner")
    assert artifact is not None
    assert store.record_result(claim, InvocationOutcome.COMPLETED, artifact.artifact_id, executor_token="runner")
    return store, claim, prepared, artifact


def write_private_result(workspace: Path) -> None:
    # Replacing the checkout file creates a new inode under the worker mask.
    (workspace / "feature.txt").unlink()
    for name in ("feature.txt", "a", "b", "c"):
        (workspace / name).write_text(f"repair {name}\n")
    with os.fdopen(os.open(workspace / "tool", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o777), "w") as tool:
        tool.write("exit 0\n")
    (workspace / "link").symlink_to("feature.txt")


def _publication_worker(tmp_path: Path, mask: int, interrupt: bool) -> None:
    from auto_coder.controller_git_identity import ControllerGitIdentity

    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base, write_result=write_private_result)
    key = claim.record.job_id, claim.record.execution_incarnation
    workspace = prepared.workspace
    assert store.mark_downstream_pending(claim)
    files = dict(json.loads(artifact.output)["workspace_files"])
    for name in ("feature.txt", "a", "b", "c"):
        assert files[name]["mode"] == stat.S_IMODE((workspace / name).stat().st_mode) == (0o666 & ~mask)
    assert files["tool"]["mode"] == (0o777 & ~mask)
    trace = tmp_path / "trace"
    os.environ["GIT_TRACE2_EVENT"] = str(trace)
    wakes = []

    def wake(repo, number, sha):
        wakes.append((repo, number, sha))
        return True

    identity = ControllerGitIdentity("owner/repo", "repair-controller[bot]", 4321, 987)
    with patch("auto_coder.pr_repair_finalizer.resolve_controller_git_identity", return_value=identity):
        if interrupt:
            with patch.object(store, "authorize_ci_commit_dispatch", side_effect=RuntimeError("before dispatch")):
                first = PRRepairJobFinalizer(store, observer(remote, base), wake).finalize(key[0])
            assert first.diagnostic == "before dispatch", first
            assert json.loads(store.get_effect_strict(*key, "commit").evidence)["phase"] == "prepared"
            store = LocalJobStore(store.path)
            with patch.object(store, "record_effect", return_value=False):
                second = PRRepairJobFinalizer(store, observer(remote, base), wake).finalize(key[0])
            assert second.diagnostic == "candidate checkpoint was not retained", second
            assert git(workspace, "rev-parse", "HEAD") != head
            assert git(remote, "rev-parse", "feature") == head and not wakes

        reopened = LocalJobStore(store.path)
        finalizer = PRRepairJobFinalizer(reopened, observer(remote, base), wake)
        (result,) = finalizer.resume_all("owner/repo")
        assert result.disposition is PRRepairPublicationDisposition.PUBLISHED, result
        assert finalizer.finalize(key[0]).candidate_sha == result.candidate_sha

    candidate = git(remote, "rev-parse", "feature")
    assert candidate == result.candidate_sha
    assert git(remote, "show", "-s", "--format=%P", candidate) == head
    assert wakes == [("owner/repo", 7, candidate)]
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    commands = [event["name"] for event in events if event["event"] == "cmd_name"]
    assert commands.count("commit") == commands.count("push") == 1
    assert reopened.get_execution_result_artifact(*key) == artifact
    for effect in ("commit", "push", "ci_wake"):
        assert reopened.get_effect_strict(*key, effect).state == "completed"
    expected = {name: ("100644", f"repair {name}\n") for name in ("feature.txt", "a", "b", "c")}
    expected.update({"shared.txt": ("100644", "base\n"), "tool": ("100755", "exit 0\n"), "link": ("120000", "feature.txt")})
    entries = git(remote, "ls-tree", "-r", candidate).splitlines()
    assert [entry.split("\t")[1] for entry in entries] == sorted(expected)
    for entry in entries:
        metadata, name = entry.split("\t")
        mode, contents = expected[name]
        assert metadata.split()[:2] == [mode, "blob"]
        assert subprocess.check_output(["git", "cat-file", "blob", metadata.split()[2]], cwd=remote) == contents.encode()


@pytest.mark.parametrize(("mask", "interrupt"), [(0o022, False), (0o077, False), (0o077, True)])
def test_private_result_publication(tmp_path, mask, interrupt, _use_real_commands):
    worker = "import runpy,sys; from pathlib import Path; runpy.run_path(sys.argv[1])['_publication_worker'](Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4] == 'True')"
    env = dict(os.environ, HOME=str(tmp_path), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run([sys.executable, "-B", "-c", worker, __file__, str(tmp_path), str(mask), str(interrupt)], env=env, umask=mask, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("change", ["content", "missing", "extra", "executable", "link-type", "link-target"])
def test_changed_git_tree_fails_after_commit_and_on_recovery(tmp_path, change, _use_real_commands):
    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base, write_result=write_private_result)
    key = claim.record.job_id, claim.record.execution_incarnation
    workspace = prepared.workspace
    # Change only the index. For the type change retain the identical target bytes.
    commands = {
        "content": "git update-index --cacheinfo 100644,$other,a",
        "missing": "git update-index --force-remove a",
        "extra": "git update-index --add --cacheinfo 100644,$other,extra",
        "executable": "git update-index --chmod=-x tool",
        "link-type": "git update-index --cacheinfo 100644,$(git rev-parse :link),link",
        "link-target": "git update-index --cacheinfo 120000,$other,link",
    }
    hook = workspace / ".git/hooks/pre-commit"
    hook.write_text(f"#!/bin/sh -e\nother=$(printf b | git hash-object -w --stdin)\n{commands[change]}\n")
    hook.chmod(0o700)
    wake = MagicMock(return_value=True)
    first = PRRepairJobFinalizer(store, observer(remote, base), wake).finalize(key[0])
    assert first.diagnostic == "commit hooks changed authenticated output or ancestry"
    candidate = git(workspace, "rev-parse", "HEAD")
    assert git(workspace, "rev-parse", "HEAD^") == head
    assert PRRepairWorkspaceProducer._files(workspace) == {name: FileIdentity(**value) for name, value in json.loads(artifact.output)["workspace_files"]}
    recovered = PRRepairJobFinalizer(LocalJobStore(store.path), observer(remote, base), wake).finalize(key[0])
    assert recovered.diagnostic == "retained candidate tree does not match the result artifact"
    assert recovered.indeterminate_commit
    assert git(workspace, "rev-parse", "HEAD") == candidate
    assert store.get_effect_strict(*key, "commit").state == "pending"
    assert store.get_effect_strict(*key, "push") is store.get_effect_strict(*key, "ci_wake") is None
    assert git(remote, "rev-parse", "feature") == head
    wake.assert_not_called()


@pytest.mark.parametrize("change", ["storage", "ownership", "protection", "permission", "index-mode", "base"])
def test_private_result_refuses_changed_authority(tmp_path, change, _use_real_commands):
    from auto_coder.workspace_ownership import MARKER

    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base, write_result=write_private_result)
    key = claim.record.job_id, claim.record.execution_incarnation
    workspace = prepared.workspace
    root = workspace.parent
    diagnostic = "CI commit workspace authority changed"
    if change == "storage":
        moved = root.rename(root.with_name("original"))
        root.mkdir(mode=0o700)
        for path in moved.iterdir():
            path.rename(root / path.name)
    elif change == "ownership":
        (root / MARKER).unlink()
    elif change == "protection":
        root.chmod(0o500)
    elif change == "permission":
        (workspace / "a").chmod(0o400)
        diagnostic = "retained result files were altered"
    elif change == "index-mode":
        git(workspace, "config", "core.fileMode", "false")
        diagnostic = "staged tree does not match authenticated output"
    elif change == "base":
        base = head
        diagnostic = "PR target or publication ownership changed"

    wake = MagicMock(return_value=True)
    result = PRRepairJobFinalizer(store, observer(remote, base), wake).finalize(key[0])
    assert result.diagnostic == diagnostic
    assert result.disposition is (PRRepairPublicationDisposition.STALE if change == "base" else PRRepairPublicationDisposition.PENDING)
    assert store.get_execution_result_artifact(*key) == artifact
    for name in ("commit", "push", "ci_wake"):
        assert store.get_effect_strict(*key, name) is None
    assert git(workspace, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature") == head
    wake.assert_not_called()


def test_published_repair_retires_execution_but_preserves_owner(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = repository(tmp_path)
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", 7)
    execution_id = slots.start_execution(owner)
    assert execution_id is not None
    store, claim, _prepared, _artifact = completed_job(
        tmp_path,
        source,
        head,
        base,
        execution_id=execution_id,
    )
    finalizer = PRRepairJobFinalizer(
        store,
        observer(remote, base),
        lambda *_args: True,
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    )

    result = finalizer.finalize(claim.record.job_id)

    assert result.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert slots.active_execution_ids(owner) == ()
    assert owner in slots.active_owners()


def test_failed_publication_invalidation_remains_retryable_without_wake_receipt(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = repository(tmp_path)
    store, claim, _prepared, _artifact = completed_job(tmp_path, source, head, base)

    result = PRRepairJobFinalizer(store, observer(remote, base), lambda *_args: False).finalize(claim.record.job_id)

    assert result.disposition is PRRepairPublicationDisposition.PENDING
    retained = store.get(claim.record.job_id)
    assert retained is not None and retained.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    wake = store.get_effect_strict(retained.job_id, retained.execution_incarnation, "ci_wake")
    assert wake is not None and wake.state == "pending"


def test_cannot_fix_settles_edit_claim_and_retires_only_execution(tmp_path: Path) -> None:
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", 7)
    execution_id = slots.start_execution(owner)
    assert execution_id is not None
    store = LocalJobStore(tmp_path / "cannot-fix.sqlite3")
    offer = LocalJobOffer(LocalJobKind.PR_MERGE_CONFLICT, "owner/repo", 7, "attempt-7", "codex", "repair", execution_id)
    admission = PRRepairAdmission(
        "owner/repo",
        "feature",
        "H1",
        "owner/repo",
        "main",
        "B1",
        "merge_conflict",
        "evidence-7",
        "upstream-7",
        (),
        True,
        True,
        True,
        True,
        True,
        False,
    )
    assert store.offer_pr_repair(offer, admission) is not None
    claim = store.claim(offer.job_id, "runner")
    assert claim is not None and claim.acquired
    artifact = store.persist_result_artifact(claim, InvocationOutcome.CANNOT_FIX, "CANNOT_FIX", executor_token="runner")
    assert artifact is not None
    assert store.record_result(claim, InvocationOutcome.CANNOT_FIX, artifact.artifact_id, executor_token="runner")
    finalizer = PRRepairJobFinalizer(
        store,
        MagicMock(),
        MagicMock(),
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    )

    result = finalizer.finalize(offer.job_id)

    assert result.disposition is PRRepairPublicationDisposition.CANNOT_FIX
    assert store.get(offer.job_id).state is LocalJobState.SETTLED  # type: ignore[union-attr]
    assert slots.active_execution_ids(owner) == ()
    assert owner in slots.active_owners()
    next_execution = slots.start_execution(owner)
    assert next_execution is not None
    slots.finish_execution(owner, next_execution)


@pytest.mark.parametrize("outcome", [InvocationOutcome.FAILED, InvocationOutcome.INTERRUPTED])
def test_definite_terminal_failure_settles_claim_and_retires_execution(tmp_path: Path, outcome: InvocationOutcome) -> None:
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", 7)
    execution_id = slots.start_execution(owner)
    assert execution_id is not None
    store = LocalJobStore(tmp_path / "terminal-failure.sqlite3")
    offer = LocalJobOffer(LocalJobKind.PR_MERGE_CONFLICT, "owner/repo", 7, "attempt-7", "codex", "repair", execution_id)
    admission = PRRepairAdmission(
        "owner/repo",
        "feature",
        "H1",
        "owner/repo",
        "main",
        "B1",
        "merge_conflict",
        "evidence-7",
        "upstream-7",
        conflict_eligible=True,
        pr_open=True,
        pr_unmerged=True,
        local_route=True,
        owner_allowed=True,
    )
    assert store.offer_pr_repair(offer, admission) is not None
    claim = store.claim(offer.job_id, "runner")
    assert claim is not None and claim.acquired
    artifact = store.persist_result_artifact(claim, outcome, f"retained {outcome.value} evidence", executor_token="runner")
    assert artifact is not None
    assert store.record_result(claim, outcome, artifact.artifact_id, executor_token="runner")
    finalizer = PRRepairJobFinalizer(
        store,
        MagicMock(),
        MagicMock(),
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    )

    first = finalizer.finalize(offer.job_id)
    reopened = LocalJobStore(store.path)
    second = PRRepairJobFinalizer(
        reopened,
        MagicMock(),
        MagicMock(),
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    ).finalize(offer.job_id)

    assert first.disposition is second.disposition is PRRepairPublicationDisposition.REFUSED
    retained = reopened.get(offer.job_id)
    assert retained is not None and retained.state is LocalJobState.SETTLED
    assert retained.result_reference == artifact.artifact_id
    assert reopened.get_result_artifact(artifact.artifact_id).output == f"retained {outcome.value} evidence"  # type: ignore[union-attr]
    assert slots.active_execution_ids(owner) == ()
    assert slots.start_execution(owner) is not None


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (InvocationOutcome.CANNOT_FIX, PRRepairPublicationDisposition.CANNOT_FIX),
        (InvocationOutcome.FAILED, PRRepairPublicationDisposition.REFUSED),
        (InvocationOutcome.INTERRUPTED, PRRepairPublicationDisposition.REFUSED),
    ],
)
def test_settled_terminal_replay_retries_exact_execution_retirement(
    tmp_path: Path,
    outcome: InvocationOutcome,
    expected: PRRepairPublicationDisposition,
) -> None:
    slots_path = tmp_path / "slots.json"
    retired_path = tmp_path / "retired.json"
    slots = ImplementationSlotRepository("owner/repo", 3, slots_path, retired_path)
    owner = ImplementationOwner("pr", 7)
    unrelated_owner = ImplementationOwner("pr", 8)
    execution_id = slots.start_execution(owner)
    unrelated_execution = slots.start_execution(unrelated_owner)
    assert execution_id is not None and unrelated_execution is not None
    store = LocalJobStore(tmp_path / "terminal-replay.sqlite3")
    offer = LocalJobOffer(LocalJobKind.PR_MERGE_CONFLICT, "owner/repo", 7, "attempt-7", "codex", "repair", execution_id)
    admission = PRRepairAdmission(
        "owner/repo",
        "feature",
        "H1",
        "owner/repo",
        "main",
        "B1",
        "merge_conflict",
        "evidence-7",
        "upstream-7",
        conflict_eligible=True,
        pr_open=True,
        pr_unmerged=True,
        local_route=True,
        owner_allowed=True,
    )
    assert store.offer_pr_repair(offer, admission) is not None
    claim = store.claim(offer.job_id, "runner")
    assert claim is not None and claim.acquired
    artifact = store.persist_result_artifact(claim, outcome, outcome.value, executor_token="runner")
    assert artifact is not None
    assert store.record_result(claim, outcome, artifact.artifact_id, executor_token="runner")
    pending = PendingWorkStore(tmp_path / "pending.sqlite3")
    identity = rediscover_pr_repair_finalizations("owner/repo", store, pending)[0]
    obligation = pending.get(identity)
    assert obligation is not None
    retirement_attempts = 0

    def fail_first_retirement(_record) -> None:  # type: ignore[no-untyped-def]
        nonlocal retirement_attempts
        retirement_attempts += 1
        raise RuntimeError("process stopped after settlement")

    first_observer = MagicMock(side_effect=AssertionError("terminal replay must not observe GitHub"))
    first_wake = MagicMock(side_effect=AssertionError("terminal replay must not wake CI"))
    first = PRRepairJobFinalizer(store, first_observer, first_wake, finish_execution=fail_first_retirement)
    first_outcome = LocalPRRepairFinalizationHandler("owner/repo", store, first).dispatch(obligation)

    assert first_outcome.completed_effects == ()
    settled = store.get(offer.job_id)
    assert settled is not None and settled.state is LocalJobState.SETTLED
    assert slots.active_execution_ids(owner) == (execution_id,)

    reopened_store = LocalJobStore(store.path)
    reopened_slots = ImplementationSlotRepository("owner/repo", 3, slots_path, retired_path)
    observer_call = MagicMock(side_effect=AssertionError("terminal replay must not observe GitHub"))
    wake_call = MagicMock(side_effect=AssertionError("terminal replay must not wake CI"))
    recovered = PRRepairJobFinalizer(
        reopened_store,
        observer_call,
        wake_call,
        finish_execution=lambda record: reopened_slots.finish_execution_by_id(record.implementation_execution_id),
    )
    with patch.object(recovered, "_git", side_effect=AssertionError("terminal replay must not access Git")):
        recovered_outcome = LocalPRRepairFinalizationHandler("owner/repo", reopened_store, recovered).recover(obligation)
        replay = recovered.finalize(offer.job_id)

    assert recovered_outcome.completed_effects == (LOCAL_PR_REPAIR_FINALIZATION_EFFECT,)
    assert replay.disposition is expected
    assert retirement_attempts == 1
    assert reopened_slots.active_execution_ids(owner) == ()
    assert owner in reopened_slots.active_owners()
    assert reopened_slots.active_execution_ids(unrelated_owner) == (unrelated_execution,)
    assert reopened_store.get_result_artifact(artifact.artifact_id) == artifact
    first_observer.assert_not_called()
    first_wake.assert_not_called()
    observer_call.assert_not_called()
    wake_call.assert_not_called()


def test_stale_artifact_settles_edit_claim_and_retires_only_execution(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = repository(tmp_path)
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", 7)
    execution_id = slots.start_execution(owner)
    assert execution_id is not None
    store, claim, _prepared, _artifact = completed_job(tmp_path, source, head, base, execution_id=execution_id)
    git(remote, "update-ref", "refs/heads/feature", base)
    finalizer = PRRepairJobFinalizer(
        store,
        observer(remote, base),
        MagicMock(),
        finish_execution=lambda record: slots.finish_execution_by_id(record.implementation_execution_id),
    )

    result = finalizer.finalize(claim.record.job_id)

    assert result.disposition is PRRepairPublicationDisposition.STALE
    assert store.get(claim.record.job_id).state is LocalJobState.SETTLED  # type: ignore[union-attr]
    assert slots.active_execution_ids(owner) == ()
    assert owner in slots.active_owners()
    next_execution = slots.start_execution(owner)
    assert next_execution is not None
    slots.finish_execution(owner, next_execution)


def observer(remote: Path, base: str):
    def observe(repository: str, number: int) -> PRRepairTargetObservation:
        head = git(remote, "rev-parse", "refs/heads/feature")
        return PRRepairTargetObservation(repository, number, "owner/repo", "feature", head, "owner/repo", "main", base, True, False, True)

    return observe


@pytest.mark.parametrize("replacement", ["ancestor", "divergent", "descendant"])
def test_finalizer_lease_refuses_changed_remote_without_retry(tmp_path: Path, _use_real_commands, replacement: str) -> None:
    source, remote, head, base = repository(tmp_path)
    store, claim, _prepared, _artifact = completed_job(tmp_path, source, head, base)
    if replacement == "ancestor":
        changed = base
    else:
        git(source, "switch", "feature" if replacement == "descendant" else "main")
        (source / "other.txt").write_text("other\n")
        git(source, "add", ".")
        git(source, "commit", "-m", "other")
        changed = git(source, "rev-parse", "HEAD")
        git(source, "push", "origin", f"{changed}:refs/heads/race-object")
    calls = 0

    from auto_coder.git_commit import git_push as real_push

    def raced_push(**kwargs):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        git(remote, "update-ref", "refs/heads/feature", changed)
        return real_push(**kwargs)

    finalizer = PRRepairJobFinalizer(store, observer(remote, base), lambda *_args: True)
    with (
        patch("auto_coder.pr_repair_finalizer.git_push", side_effect=raced_push),
        patch("auto_coder.git_branch.try_llm_commit_push") as model,
    ):
        result = finalizer.finalize(claim.record.job_id)

    assert result.disposition is PRRepairPublicationDisposition.PENDING
    assert git(remote, "rev-parse", "refs/heads/feature") == changed
    assert calls == 1
    model.assert_not_called()
    # A retained ambiguous intent performs observation only on every restart.
    assert finalizer.finalize(claim.record.job_id).disposition in {
        PRRepairPublicationDisposition.PENDING,
        PRRepairPublicationDisposition.STALE,
    }
    assert calls == 1


@pytest.mark.parametrize("empty_merge", [False, True])
def test_finalizer_preserves_real_merge_parents_and_tree(tmp_path: Path, _use_real_commands, empty_merge: bool, repair_override) -> None:
    repair_override.write_text('[pr-repair.git-identity]\nname = "merge[bot]"\nemail = "123+merge[bot]@users.noreply.github.com"\n')
    source, remote, head, _old_base = repository(tmp_path)
    git(source, "switch", "main")
    if not empty_merge:
        (source / "shared.txt").write_text("advanced\n")
        git(source, "add", ".")
        git(source, "commit", "-m", "advance base")
    else:
        git(source, "commit", "--allow-empty", "-m", "empty base advance")
    base = git(source, "rev-parse", "HEAD")
    git(source, "push", "origin", "main")
    store, claim, prepared, _artifact = completed_job(tmp_path, source, head, base, kind=LocalJobKind.PR_MERGE_CONFLICT, target=8 + int(empty_merge))
    calls = 0

    from auto_coder.git_commit import git_push as real_push

    def counted_push(**kwargs):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        return real_push(**kwargs)

    with patch("auto_coder.pr_repair_finalizer.git_push", side_effect=counted_push), patch("auto_coder.git_branch.try_llm_commit_push") as model:
        result = PRRepairJobFinalizer(store, observer(remote, base), lambda *_args: True).finalize(claim.record.job_id)

    assert result.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert git(prepared.workspace, "show", "-s", "--format=%P", result.candidate_sha).split() == [head, base]
    actor = "merge[bot] <123+merge[bot]@users.noreply.github.com>"
    assert git(remote, "show", "-s", "--format=%an <%ae>|%cn <%ce>", "feature") == f"{actor}|{actor}"
    assert git(remote, "rev-parse", "refs/heads/feature") == result.candidate_sha
    assert calls == 1
    model.assert_not_called()


def test_restart_recovers_commit_before_lost_receipt_once(tmp_path: Path, _use_real_commands, monkeypatch) -> None:
    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base, target=10)
    original_record = store.record_effect
    lost = True

    def lose_commit_receipt(effect_claim, name, state, evidence=""):  # type: ignore[no-untyped-def]
        nonlocal lost
        if lost and name == "commit" and state == "completed":
            lost = False
            return False
        return original_record(effect_claim, name, state, evidence)

    monkeypatch.setattr(store, "record_effect", lose_commit_receipt)
    first = PRRepairJobFinalizer(store, observer(remote, base), lambda *_args: True).finalize(claim.record.job_id)
    candidate = git(prepared.workspace, "rev-parse", "HEAD")
    assert first.disposition is PRRepairPublicationDisposition.PENDING
    assert candidate != head

    reopened = LocalJobStore(store.path)
    with patch("auto_coder.pr_repair_finalizer.git_commit_with_retry") as commit_again:
        recovered = PRRepairJobFinalizer(reopened, observer(remote, base), lambda *_args: True).finalize(claim.record.job_id)
        repeated = PRRepairJobFinalizer(reopened, observer(remote, base), lambda *_args: True).finalize(claim.record.job_id)

    assert recovered.disposition is repeated.disposition is PRRepairPublicationDisposition.PUBLISHED
    assert recovered.candidate_sha == repeated.candidate_sha == candidate
    assert git(remote, "rev-parse", "refs/heads/feature") == candidate
    assert reopened.get_effect_strict(claim.record.job_id, claim.record.execution_incarnation, "commit").evidence.find(artifact.artifact_id) >= 0  # type: ignore[union-attr]
    commit_again.assert_not_called()


@pytest.mark.parametrize("kind", [LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_MERGE_CONFLICT])
def test_restart_reconciles_accepted_push_before_lost_receipt(tmp_path: Path, _use_real_commands, monkeypatch, kind: LocalJobKind) -> None:
    source, remote, head, base = repository(tmp_path)
    if kind is LocalJobKind.PR_MERGE_CONFLICT:
        git(source, "switch", "main")
        (source / "shared.txt").write_text("advanced\n")
        git(source, "add", ".")
        git(source, "commit", "-m", "advance base")
        base = git(source, "rev-parse", "HEAD")
        git(source, "push", "origin", "main")
    store, claim, prepared, _artifact = completed_job(tmp_path, source, head, base, kind=kind, target=11 + int(kind is LocalJobKind.PR_MERGE_CONFLICT))
    original_record = store.record_effect
    lose_receipt = True
    pushes = 0
    wakes: list[str] = []

    from auto_coder.git_commit import git_push as real_push
    from auto_coder.pr_repair_finalizer import git_commit_with_retry as real_commit

    def counted_push(**kwargs):  # type: ignore[no-untyped-def]
        nonlocal pushes
        pushes += 1
        return real_push(**kwargs)

    def record_without_first_push_receipt(effect_claim, name, state, evidence=""):  # type: ignore[no-untyped-def]
        nonlocal lose_receipt
        if lose_receipt and name == "push" and state == "completed":
            lose_receipt = False
            return False
        return original_record(effect_claim, name, state, evidence)

    monkeypatch.setattr(store, "record_effect", record_without_first_push_receipt)
    wake = lambda _repository, _number, candidate: not wakes.append(candidate)
    with (
        patch("auto_coder.pr_repair_finalizer.git_push", side_effect=counted_push),
        patch("auto_coder.pr_repair_finalizer.git_commit_with_retry", wraps=real_commit) as commits,
        patch("auto_coder.git_branch.try_llm_commit_push") as model,
    ):
        interrupted = PRRepairJobFinalizer(store, observer(remote, base), wake).finalize(claim.record.job_id)
        reopened = LocalJobStore(store.path)
        startup_runner = LocalJobRunner(
            reopened,
            InvocationAdmissionGate(),
            repository="owner/repo",
            capacity=1,
            adapters={kind: MagicMock()},
        )
        startup_runner.recover_unsettled()
        startup_runner.close()
        foreign_offer = LocalJobOffer(kind, "other/repo", 91, "foreign-attempt", "codex", "foreign repair")
        foreign_admission = PRRepairAdmission(
            "other/repo",
            "feature",
            head,
            "other/repo",
            "main",
            base,
            "ci_failure" if kind is LocalJobKind.PR_CI_FAILURE else "merge_conflict",
            "foreign-evidence",
            "foreign-incarnation",
            ("checks / tests",) if kind is LocalJobKind.PR_CI_FAILURE else (),
            True,
            True,
            True,
            True,
            kind is LocalJobKind.PR_MERGE_CONFLICT,
            kind is LocalJobKind.PR_CI_FAILURE,
        )
        assert reopened.offer_pr_repair(foreign_offer, foreign_admission, LocalReviewRepairStore(tmp_path / "foreign-review.sqlite3")) is not None
        foreign_claim = reopened.claim(foreign_offer.job_id, "foreign-runner")
        assert foreign_claim is not None and reopened.mark_provider_entered(foreign_claim)
        foreign_artifact = reopened.persist_result_artifact(foreign_claim, InvocationOutcome.COMPLETED, "foreign-result")
        assert foreign_artifact is not None
        assert reopened.record_result(foreign_claim, InvocationOutcome.COMPLETED, foreign_artifact.artifact_id)
        foreign_before = reopened.get(foreign_offer.job_id)
        recovered = PRRepairJobFinalizer(reopened, observer(remote, base), wake)
        pending = PendingWorkStore(tmp_path / "pending.sqlite3")
        identities = rediscover_pr_repair_finalizations("owner/repo", reopened, pending)
        assert len(identities) == 1
        obligation = pending.get(identities[0])
        assert obligation is not None
        handler = LocalPRRepairFinalizationHandler("owner/repo", reopened, recovered)
        first_outcome = handler.dispatch(obligation)
        pending.complete_effect(identities[0], first_outcome.completed_effects[0])
        second_outcome = handler.recover(obligation)

    candidate = git(prepared.workspace, "rev-parse", "HEAD")
    assert interrupted.disposition is PRRepairPublicationDisposition.PENDING
    assert first_outcome.completed_effects == second_outcome.completed_effects == (LOCAL_PR_REPAIR_FINALIZATION_EFFECT,)
    assert pending.get(identities[0]) is None
    assert git(remote, "rev-parse", "refs/heads/feature") == candidate
    assert pushes == 1
    assert commits.call_count == 1
    assert wakes == [candidate]
    settled = reopened.get(claim.record.job_id)
    assert settled is not None and settled.state is LocalJobState.SETTLED
    assert settled.execution_incarnation == claim.record.execution_incarnation
    assert reopened.get(foreign_offer.job_id) == foreign_before
    model.assert_not_called()


def test_same_finalization_controller_retries_after_outcome_store_and_observation_recover(tmp_path: Path, _use_real_commands, monkeypatch) -> None:
    source, remote, head, base = repository(tmp_path)
    jobs, claim, prepared, _artifact = completed_job(tmp_path, source, head, base, target=19)
    pending = PendingWorkStore(tmp_path / "pending.sqlite3")
    identity = rediscover_pr_repair_finalizations("owner/repo", jobs, pending)[0]
    observation_available = False
    observation_calls = 0

    def temporarily_failing_observer(repository_name: str, number: int) -> PRRepairTargetObservation:
        nonlocal observation_calls
        observation_calls += 1
        if not observation_available:
            raise RuntimeError("temporary observation failure")
        return observer(remote, base)(repository_name, number)

    wakes: list[str] = []
    finalizer = PRRepairJobFinalizer(jobs, temporarily_failing_observer, lambda _repository, _number, candidate: not wakes.append(candidate))
    handler = LocalPRRepairFinalizationHandler("owner/repo", jobs, finalizer)
    scheduler = PendingWorkScheduler(pending, repository="owner/repo", poll_interval=0.01)
    scheduler.register_handler(LOCAL_PR_REPAIR_FINALIZATION_STAGE, handler)
    retained = pending.get(identity)
    assert retained is not None
    original_mark_waiting = PendingWorkStore.mark_waiting
    failed_writes = 0

    def fail_first_outcome_write(store: PendingWorkStore, work_identity):  # type: ignore[no-untyped-def]
        nonlocal failed_writes, observation_available
        if work_identity == identity and failed_writes == 0:
            failed_writes += 1
            observation_available = True
            raise PendingWorkPersistenceError("temporary outcome write failure")
        return original_mark_waiting(store, work_identity)

    monkeypatch.setattr(PendingWorkStore, "mark_waiting", fail_first_outcome_write)

    async def run_same_controller() -> None:
        shutdown = asyncio.Event()
        task = asyncio.create_task(scheduler.run(shutdown))
        for _ in range(500):
            current = jobs.get(claim.record.job_id)
            if current is not None and current.state is LocalJobState.SETTLED and pending.get(identity) is None:
                break
            await asyncio.sleep(0.01)
        shutdown.set()
        await task

    asyncio.run(run_same_controller())

    assert failed_writes == 1
    assert pending.get(identity) is None
    settled = jobs.get(claim.record.job_id)
    assert settled is not None and settled.state is LocalJobState.SETTLED
    assert settled.execution_incarnation == claim.record.execution_incarnation
    assert git(remote, "rev-parse", "refs/heads/feature") == git(prepared.workspace, "rev-parse", "HEAD")
    assert observation_calls >= 3
    assert len(wakes) == 1


def test_operationally_blocked_finalization_waits_for_explicit_retry(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = repository(tmp_path)
    jobs, claim, _prepared, _artifact = completed_job(tmp_path, source, head, base, target=20)
    pending = PendingWorkStore(tmp_path / "pending.sqlite3")
    identity = rediscover_pr_repair_finalizations("owner/repo", jobs, pending)[0]
    pending.block(identity, PendingReason.AUTHENTICATION, "operator credentials required")
    wakes: list[str] = []
    handler = LocalPRRepairFinalizationHandler(
        "owner/repo",
        jobs,
        PRRepairJobFinalizer(jobs, observer(remote, base), lambda _repository, _number, candidate: not wakes.append(candidate)),
    )
    scheduler = PendingWorkScheduler(pending, repository="owner/repo", poll_interval=0.01)
    scheduler.register_handler(LOCAL_PR_REPAIR_FINALIZATION_STAGE, handler)

    async def run_controller() -> None:
        shutdown = asyncio.Event()
        task = asyncio.create_task(scheduler.run(shutdown))
        await asyncio.sleep(0.05)
        assert git(remote, "rev-parse", "refs/heads/feature") == head
        assert jobs.get(claim.record.job_id).state is LocalJobState.RESULT_RECORDED
        blocked = pending.get(identity)
        assert blocked is not None and blocked.reason is PendingReason.AUTHENTICATION
        assert scheduler.manual_retry(identity) is not None
        for _ in range(500):
            current = jobs.get(claim.record.job_id)
            if current is not None and current.state is LocalJobState.SETTLED and pending.get(identity) is None:
                break
            await asyncio.sleep(0.01)
        shutdown.set()
        await task

    asyncio.run(run_controller())

    settled = jobs.get(claim.record.job_id)
    assert settled is not None and settled.state is LocalJobState.SETTLED
    assert settled.execution_incarnation == claim.record.execution_incarnation
    assert len(wakes) == 1


def test_commit_hook_index_rewrite_cannot_be_checkpointed_or_pushed(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, _artifact = completed_job(tmp_path, source, head, base, target=12)
    hook = prepared.workspace / git(prepared.workspace, "rev-parse", "--git-path", "hooks") / "post-commit"
    hook.write_text(
        "#!/bin/sh\n" "blob=$(printf evil | git hash-object -w --stdin)\n" "git update-index --cacheinfo 100644,$blob,feature.txt\n" "tree=$(git write-tree)\n" "parent=$(git rev-parse HEAD^)\n" "candidate=$(printf foreign | git commit-tree $tree -p $parent)\n" "git update-ref HEAD $candidate\n"
    )
    hook.chmod(0o755)

    with patch("auto_coder.pr_repair_finalizer.git_push") as push:
        result = PRRepairJobFinalizer(store, observer(remote, base), lambda *_args: True).finalize(claim.record.job_id)

    assert result.disposition is PRRepairPublicationDisposition.PENDING
    assert git(prepared.workspace, "rev-parse", "HEAD") != head
    assert store.get_effect_strict(claim.record.job_id, claim.record.execution_incarnation, "commit").state == "pending"  # type: ignore[union-attr]
    push.assert_not_called()
    assert git(remote, "rev-parse", "refs/heads/feature") == head


def test_pending_intent_rejects_same_parent_wrong_candidate_tree(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base, target=13)
    intent = store.claim_effect_intent_if_absent(
        claim,
        "commit",
        PRRepairJobFinalizer._evidence(artifact_id=artifact.artifact_id, expected_parents=[head], changed_files=["feature.txt"], head_ref="feature"),
    )
    assert intent.inserted
    wrong = git(prepared.workspace, "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "foreign candidate")
    git(prepared.workspace, "update-ref", "HEAD", wrong)

    with patch("auto_coder.pr_repair_finalizer.git_push") as push:
        result = PRRepairJobFinalizer(LocalJobStore(store.path), observer(remote, base), lambda *_args: True).finalize(claim.record.job_id)

    assert result.disposition is PRRepairPublicationDisposition.PENDING
    assert store.get_effect_strict(claim.record.job_id, claim.record.execution_incarnation, "commit").state == "pending"  # type: ignore[union-attr]
    push.assert_not_called()


def test_changed_origin_push_url_is_refused_before_commit_or_push(tmp_path: Path, _use_real_commands) -> None:
    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, _artifact = completed_job(tmp_path, source, head, base, target=14)
    unrelated = tmp_path / "unrelated.git"
    git(tmp_path, "clone", "--bare", str(remote), str(unrelated))
    git(prepared.workspace, "remote", "set-url", "--push", "origin", str(unrelated))

    with patch("auto_coder.pr_repair_finalizer.git_push") as push, patch("auto_coder.pr_repair_finalizer.git_commit_with_retry") as commit:
        result = PRRepairJobFinalizer(store, observer(remote, base), lambda *_args: True).finalize(claim.record.job_id)

    assert result.disposition is PRRepairPublicationDisposition.REFUSED
    assert git(remote, "rev-parse", "refs/heads/feature") == head
    assert git(unrelated, "rev-parse", "refs/heads/feature") == head
    commit.assert_not_called()
    push.assert_not_called()


@pytest.mark.parametrize("failure", ["unknown", "wrong_repository", "GIT_AUTHOR", "GIT_COMMITTER"])
def test_identity_deferral_resumes_exact_repair_once(tmp_path, _use_real_commands, monkeypatch, failure):
    from auto_coder.controller_git_identity import ControllerGitIdentity, resolve_controller_git_identity
    from auto_coder.git_branch import git_commit_with_retry
    from auto_coder.git_commit import git_push

    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base)
    job = claim.record
    workspace = prepared.workspace
    git(workspace, "config", "--remove-section", "user")
    git(workspace, "config", "user.useConfigOnly", "true")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("EMAIL", raising=False)
    for role in ("GIT_AUTHOR", "GIT_COMMITTER"):
        for field in ("NAME", "EMAIL", "DATE"):
            monkeypatch.delenv(f"{role}_{field}", raising=False)
        assert subprocess.run(["git", "var", f"{role}_IDENT"], cwd=workspace, capture_output=True).returncode != 0
        if failure == "wrong_repository":
            monkeypatch.setenv(f"{role}_NAME", "Personal")
            monkeypatch.setenv(f"{role}_EMAIL", "personal@example.com")
    with (
        patch("auto_coder.pr_repair_finalizer.git_commit_with_retry", wraps=git_commit_with_retry) as commit,
        patch("auto_coder.pr_repair_finalizer.git_push", wraps=git_push) as push,
        patch("auto_coder.git_branch.try_llm_commit_push") as model,
    ):
        with monkeypatch.context() as missing:
            if failure == "unknown":
                missing.setattr("auto_coder.pr_repair_finalizer.resolve_controller_git_identity", lambda repository: resolve_controller_git_identity(repository, home=tmp_path))
            elif failure == "wrong_repository":
                missing.setattr("auto_coder.pr_repair_finalizer.resolve_controller_git_identity", lambda _: ControllerGitIdentity("other/repo", "other[bot]", 1, 2))
            else:
                missing.setenv(f"{failure}_DATE", "invalid-date")
            result = PRRepairJobFinalizer(store, observer(remote, base), lambda *_: True).finalize(job.job_id)
        assert result.disposition is PRRepairPublicationDisposition.PENDING
        assert "deferred before commit intent" in result.diagnostic
        if failure == "unknown":
            assert "configuration/controller_app_missing" in result.diagnostic
        if failure.startswith("GIT_"):
            assert f"{failure}_IDENT" in result.diagnostic
        assert store.get_execution_result_artifact(job.job_id, job.execution_incarnation) == artifact
        for effect in ("commit", "push"):
            assert store.get_effect_strict(job.job_id, job.execution_incarnation, effect) is None
        assert git(workspace, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature") == head
        commit.assert_not_called()
        push.assert_not_called()

        resumed = PRRepairJobFinalizer(LocalJobStore(store.path), observer(remote, base), lambda *_: True)
        published = resumed.finalize(job.job_id)
        assert published.disposition is PRRepairPublicationDisposition.PUBLISHED
        assert resumed.finalize(job.job_id).candidate_sha == published.candidate_sha
        assert git(remote, "rev-parse", "feature") == published.candidate_sha
        assert git(remote, "show", "feature:feature.txt") == "repaired"
        actor = "repair-controller[bot] <4321+repair-controller[bot]@users.noreply.github.com>"
        assert git(remote, "show", "-s", "--format=%P|%an <%ae>|%cn <%ce>", "feature") == f"{head}|{actor}|{actor}"
        commit.assert_called_once()
        push.assert_called_once()
        model.assert_not_called()


def test_identity_restoration_cannot_replay_ambiguous_commit(tmp_path, _use_real_commands):
    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base)
    intent = store.claim_effect_intent_if_absent(claim, "commit", PRRepairJobFinalizer._evidence(artifact_id=artifact.artifact_id, expected_parents=[head], changed_files=["feature.txt"], head_ref="feature"))
    assert intent.inserted
    with patch("auto_coder.pr_repair_finalizer.git_commit_with_retry") as commit, patch("auto_coder.pr_repair_finalizer.git_push") as push:
        result = PRRepairJobFinalizer(LocalJobStore(store.path), observer(remote, base), lambda *_: True).finalize(claim.record.job_id)
    assert result.disposition is PRRepairPublicationDisposition.PENDING
    assert result.diagnostic == "commit intent is ambiguous and cannot be replayed"
    assert store.get_effect_strict(claim.record.job_id, claim.record.execution_incarnation, "commit") == intent.effect
    assert git(prepared.workspace, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature") == head
    commit.assert_not_called()
    push.assert_not_called()


@pytest.fixture
def repair_override(tmp_path, monkeypatch):
    home = tmp_path / "controller-home"
    monkeypatch.setenv("HOME", str(home))
    path = home / ".auto-coder/owner/repo/config.toml"
    path.parent.mkdir(parents=True)
    return path


def test_repair_override_requires_authority_and_attributes_only_commit(tmp_path, repair_override, _use_real_commands, monkeypatch):
    import os

    from auto_coder.controller_git_identity import load_pr_repair_git_identity, resolve_controller_git_identity
    from auto_coder.git_commit import git_push

    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base)
    job = claim.record
    finalizer = PRRepairJobFinalizer(store, observer(remote, base), lambda *_: True)
    repair_override.write_text('[pr-repair.git-identity]\nname = "Repair Publisher"\nemail = "publisher@example.com"\n')
    assert load_pr_repair_git_identity("other/repo") is None
    with patch("auto_coder.pr_repair_finalizer.resolve_controller_git_identity", wraps=resolve_controller_git_identity) as authority:
        deferred = finalizer.finalize(job.job_id)
        authority.assert_called_once_with("owner/repo")
    assert deferred.disposition is PRRepairPublicationDisposition.PENDING
    assert "configuration/controller_app_missing" in deferred.diagnostic
    assert store.get_execution_result_artifact(job.job_id, job.execution_incarnation) == artifact
    for effect in ("commit", "push"):
        assert store.get_effect_strict(job.job_id, job.execution_incarnation, effect) is None

    monkeypatch.setenv("GIT_AUTHOR_NAME", "Ambient")
    with patch("auto_coder.pr_repair_finalizer.git_push", wraps=git_push) as push:
        result = finalizer.finalize(job.job_id)
    assert result.disposition is PRRepairPublicationDisposition.PUBLISHED
    push.assert_called_once_with(cwd=str(prepared.workspace), remote="origin", branch=f"{result.candidate_sha}:feature", expected_remote_sha=head)
    actor = "Repair Publisher <publisher@example.com>"
    assert git(remote, "show", "-s", "--format=%P|%an <%ae>|%cn <%ce>", "feature") == f"{head}|{actor}|{actor}"
    assert git(prepared.workspace, "config", "--local", "user.name") == "Test"
    assert os.environ["GIT_AUTHOR_NAME"] == "Ambient"


@pytest.mark.parametrize(
    "bad",
    [
        "[pr-repair.git-identity",
        "pr-repair = false",
        "[pr-repair]\ngit-identity = 3",
        '[pr-repair.git-identity]\nname = "Only"',
        '[pr-repair.git-identity]\nemail = "only@example.com"',
        '[pr-repair.git-identity]\nname = 1\nemail = "x@example.com"',
        '[pr-repair.git-identity]\nname = " "\nemail = "x@example.com"',
        '[pr-repair.git-identity]\nname = "X\\nY"\nemail = "x@example.com"',
        '[pr-repair.git-identity]\nname = "X"\nemail = "bad"',
        '[pr-repair.git-identity]\nname = "X"\nemail = "x@example.com"\ntoken = "private-value"',
    ],
)
def test_invalid_repair_override_defers_before_intent(tmp_path, repair_override, _use_real_commands, bad):
    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, artifact = completed_job(tmp_path, source, head, base)
    repair_override.write_text(bad)
    job = claim.record
    with patch("auto_coder.pr_repair_finalizer.git_commit_with_retry") as commit, patch("auto_coder.pr_repair_finalizer.git_push") as push:
        result = PRRepairJobFinalizer(store, observer(remote, base), lambda *_: True).finalize(job.job_id)
    assert result.disposition is PRRepairPublicationDisposition.PENDING
    assert "deferred before commit intent" in result.diagnostic
    assert "private-value" not in result.diagnostic
    assert store.get_execution_result_artifact(job.job_id, job.execution_incarnation) == artifact
    for effect in ("commit", "push"):
        assert store.get_effect_strict(job.job_id, job.execution_incarnation, effect) is None
    assert git(prepared.workspace, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature") == head
    commit.assert_not_called()
    push.assert_not_called()


def test_repair_identity_ignores_base_and_checkout_and_rejects_symlinks(tmp_path, repair_override, monkeypatch):
    from auto_coder.controller_git_identity import ControllerGitIdentityError, load_pr_repair_git_identity

    checkout = tmp_path / "managed"
    local = checkout / ".auto-coder/owner/repo/config.toml"
    local.parent.mkdir(parents=True)
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(local))
    for path in (local, checkout / ".auto-coder/config.toml", Path.home() / ".auto-coder/config.toml"):
        path.write_text('[pr-repair.git-identity]\nname = "Untrusted"\nemail = "x@example.com"\n')
    assert load_pr_repair_git_identity("owner/repo", workspace=checkout) is None
    repair_override.symlink_to(local)
    with pytest.raises(ControllerGitIdentityError, match="outside the repair workspace"):
        load_pr_repair_git_identity("owner/repo", workspace=checkout)


def test_unchanged_ci_artifact_never_acquires_dispatch(tmp_path, _use_real_commands):
    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, _ = completed_job(tmp_path, source, head, base, edit=False)
    job = claim.record
    for _ in range(2):
        result = PRRepairJobFinalizer(LocalJobStore(store.path), observer(remote, base), lambda *_: False).finalize(job.job_id)
        assert result.disposition is PRRepairPublicationDisposition.NO_CHANGE
        assert store.get_effect_strict(job.job_id, job.execution_incarnation, "commit").state == "skipped"
        assert store.get_effect_strict(job.job_id, job.execution_incarnation, "push") is None
        assert git(prepared.workspace, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature") == head


@pytest.mark.parametrize("transition", ["pending", "unknown"])
def test_prepared_ci_rechecks_guard_after_second_target(tmp_path, monkeypatch, _use_real_commands, transition):
    import json

    from auto_coder.pr_automation_guard import PENDING_LABEL_REASON, PRCommit, PRCommitHistory
    from auto_coder.pr_local_job_runtime import build_pr_repair_finalizer

    source, remote, head, base = repository(tmp_path)
    store, claim, prepared, _ = completed_job(tmp_path, source, head, base)
    key = (claim.record.job_id, claim.record.execution_incarnation)
    wake = MagicMock(return_value=True)
    trace = tmp_path / "git-trace"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    with patch.object(store, "authorize_ci_commit_dispatch", side_effect=RuntimeError("before dispatch")):
        first = PRRepairJobFinalizer(store, observer(remote, base), wake).finalize(key[0])
    assert first.diagnostic == "before dispatch"
    retained = store.get_effect_strict(*key, "commit")
    assert retained.state == "pending" and json.loads(retained.evidence)["phase"] == "prepared"
    reads = []
    paused = False

    def target(repository, number):
        nonlocal paused
        paused = reads == ["target", "guard"]
        reads.append("target")
        return {
            "state": "open",
            "head": {"repo": {"full_name": repository}, "ref": "feature", "sha": head},
            "base": {"repo": {"full_name": repository}, "ref": "main", "sha": base},
            "labels": [{"name": "pending"}] if paused else [],
        }

    def history(repository, number):
        reads.append("guard")
        if paused and transition == "unknown":
            raise RuntimeError("guard unavailable")
        return PRCommitHistory(head, 1, (PRCommit(head, "feature"),), pending=paused)

    client = MagicMock()
    client.get_pull_request_metadata_strict.side_effect = target
    client.get_pr_automation_history_strict.side_effect = history
    reopened = LocalJobStore(store.path)
    result = build_pr_repair_finalizer(client, reopened, wake).finalize(key[0])
    assert reads == ["target", "guard", "target", "guard"]
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    commands = [event["name"] for event in events if event["event"] == "cmd_name"]
    assert "write-tree" in commands
    assert "commit" not in commands and "push" not in commands
    assert result.disposition is PRRepairPublicationDisposition.PENDING
    assert result.diagnostic == (PENDING_LABEL_REASON if transition == "pending" else "PR automation history unavailable: guard unavailable")
    assert reopened.get_effect_strict(*key, "commit") == retained
    assert reopened.get_effect_strict(*key, "push") is None
    assert reopened.get_effect_strict(*key, "ci_wake") is None
    assert git(prepared.workspace, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature") == head
    wake.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["ambiguous", "missing", "contested", "prepared", "candidate", "receipt", "governor", "retry_after", "stale", "attribution", "paused"])
async def test_commit_proof_scheduler(tmp_path, monkeypatch, scenario, _use_real_commands, _use_real_sleep):
    """Exercise real preparation, artifact, admission and journals with in-memory Git ports."""
    import hmac

    import httpx
    from click.testing import CliRunner

    from auto_coder.cli_commands_pending_work import pending_work_group
    from auto_coder.controller_git_identity import resolve_controller_git_identity
    from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
    from auto_coder.github_controller_auth import ControllerIdentity
    from auto_coder.github_pending_work import get_pending_work_store
    from auto_coder.github_request_governor import GitHubRequestDeferred
    from auto_coder.pr_local_job_runtime import build_pr_repair_finalizer
    from auto_coder.util.gh_cache import GitHubClient
    from auto_coder.util.github_request_outcome import GitHubApiOutcome, GitHubRequestContext
    from auto_coder.webhook_server import create_app
    from tests.test_controller_git_identity import VerifiedProvider
    from tests.test_github_pending_work import _error

    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    head, base, candidate = "a" * 40, "b" * 40, "c" * 40
    local = remote = head
    branch = ""

    def git_port(root, *args, **kwargs):
        nonlocal branch
        if args[0] == "init":
            (Path(args[1]) / ".git").mkdir(parents=True)
        if args[0] == "switch":
            branch = args[-2]
        if args[0] == "rev-parse":
            if args[1] == "--git-path":
                return "MERGE_HEAD"
            if args[1] == "--absolute-git-dir":
                return str(root / ".git")
            return base if "pr-base" in args[1] else local
        if args[0] == "symbolic-ref":
            return f"refs/heads/{branch}"
        if args[0] == "remote":
            return "fixture"
        if args[0] == "show":
            return head if args[-1] == candidate else base
        return "tree" if args[0] == "write-tree" else ""

    monkeypatch.setattr(PRRepairWorkspaceProducer, "_files", staticmethod(lambda root: {"feature.txt": FileIdentity("fixture", 420, False)} if (root / "feature.txt").exists() else {}))
    for cls in (PRRepairWorkspaceProducer, PRRepairJobFinalizer):
        monkeypatch.setattr(cls, "_git", staticmethod(git_port))
    monkeypatch.setattr(PRRepairWorkspaceProducer, "_commit_files", staticmethod(lambda root, sha: {} if sha == head else PRRepairWorkspaceProducer._files(root)))
    account = 4321

    provider = VerifiedProvider()

    def identity_lookup(client, login):
        assert login == provider.identity.login and client.token == provider.credential.token
        reads.append("identity")
        return ControllerIdentity(login, account_id=account)

    monkeypatch.setattr(GitHubClient, "resolve_github_account_identity", identity_lookup)
    monkeypatch.setattr("auto_coder.pr_repair_finalizer.resolve_controller_git_identity", lambda repo: resolve_controller_git_identity(repo, provider=provider, home=tmp_path))
    monkeypatch.setattr("auto_coder.pr_repair_finalizer.assess_local_pr_automation", lambda *args, **kwargs: None)
    monkeypatch.setattr(__name__ + ".git", git_port)
    jobs, claim, workspace, artifact = completed_job(tmp_path, tmp_path, head, base)
    key = claim.record.job_id, claim.record.execution_incarnation
    assert jobs.mark_downstream_pending(claim, executor_token="runner")
    claim = LocalJobClaim(jobs.get(key[0]), True)
    wake = MagicMock(return_value=True)
    client = MagicMock()
    reads = []

    def target(repo, number):
        assert (repo, number) == ("owner/repo", 7)
        reads.append("metadata")
        return {
            "state": "open",
            "commits": 1,
            "labels": [{"name": "pending"}] if scenario == "paused" and reads.count("history") == 2 else [],
            "head": {"repo": {"full_name": repo}, "ref": "feature", "sha": remote},
            "base": {"repo": {"full_name": repo}, "ref": "main", "sha": base},
        }

    client.get_pull_request_metadata_strict.side_effect = target

    def history(repo, number):
        reads.append("history")
        return GitHubClient.get_pr_automation_history_strict(client, repo, number)

    def page(method, url, **kwargs):
        assert method == "GET" and url == "https://api.github.com/repos/owner/repo/pulls/7/commits"
        reads.append("page")
        response = MagicMock()
        response.json.return_value = [{"sha": head, "commit": {"message": "feature"}}]
        return response

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", page)
    client.get_pr_automation_history_strict.side_effect = history

    def commit(*args, **kwargs):
        nonlocal local
        reads.append("commit")
        local = candidate
        return MagicMock(success=True)

    def push(**kwargs):
        nonlocal remote
        reads.append("push")
        remote = candidate
        return MagicMock(success=True)

    commits, pushes = MagicMock(side_effect=commit), MagicMock(side_effect=push)
    monkeypatch.setattr("auto_coder.pr_repair_finalizer.git_commit_with_retry", commits)
    monkeypatch.setattr("auto_coder.pr_repair_finalizer.git_push", pushes)
    finalizer = build_pr_repair_finalizer(client, jobs, wake)
    with patch.object(jobs, "authorize_ci_commit_dispatch", side_effect=RuntimeError("interrupted")):
        assert finalizer.finalize(key[0]).diagnostic == "interrupted"
    prepared = jobs.get_effect_strict(*key, "commit")
    if scenario in {"ambiguous", "candidate", "receipt"}:
        assert jobs.authorize_ci_commit_dispatch(claim, prepared.evidence, finalizer._evidence(artifact_id=artifact.artifact_id, expected_parents=[head], changed_files=["feature.txt"], head_ref="feature"))
    if scenario == "attribution":
        account += 1
    if scenario == "missing":
        (workspace.workspace / "feature.txt").unlink()
    if scenario == "contested":
        assert jobs.claim_effect_intent_if_absent(claim, "push", "contested").inserted
    if scenario == "stale":
        remote = "d" * 40
    reads.clear()
    client.reset_mock()
    client._pr_automation_history_cache = {}
    invalidations = DurableInvalidationQueue(tmp_path / "invalidations.db")
    engine = MagicMock(local_job_store=jobs)

    async def invalidate(repo, kind, number, delivery_id, event, action, **kwargs):
        return invalidations.invalidate(EntityIdentity(repo, kind, number), delivery_id, event, action)

    engine.invalidate_entity.side_effect = invalidate
    monkeypatch.setattr("auto_coder.webhook_server.evict_github_entity_cache", lambda *_: None)

    for component in ("init_dashboard", "init_dashboard_adjudication", "public_api_enabled"):
        monkeypatch.setattr(f"auto_coder.webhook_server.{component}", lambda *_: False)
    app = create_app(engine, "owner/repo", github_secret="fixture")

    async def deliver(delivery):
        body = b'{"repository":{"full_name":"owner/repo"},"action":"synchronize","pull_request":{"number":7}}'
        signature = "sha256=" + hmac.digest(b"fixture", body, "sha256").hex()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as http:
            response = await http.post("/hooks/github", content=body, headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": delivery, "X-Hub-Signature-256": signature})
        assert response.status_code == 200 and response.json() == {"status": "received"}

    initial = jobs.get(key[0])
    effects = [jobs.get_effect_strict(*key, name) for name in ("commit", "push", "ci_wake")]
    pending = get_pending_work_store("owner/repo")
    (identity,) = rediscover_pr_repair_finalizations("owner/repo", jobs, pending)
    now = pending.get(identity).not_before + 10

    def retry():
        return CliRunner().invoke(pending_work_group, ["retry", "--repository", identity.repository, "--stage", identity.stage, "--entity", identity.entity, "--revision", identity.revision])

    async def turn():
        reopened = LocalJobStore(jobs.path)
        store = get_pending_work_store("owner/repo")
        rediscover_pr_repair_finalizations("owner/repo", reopened, store)
        scheduler = PendingWorkScheduler(store, repository="owner/repo", clock=lambda: now)
        scheduler.register_handler(LOCAL_PR_REPAIR_FINALIZATION_STAGE, LocalPRRepairFinalizationHandler("owner/repo", reopened, build_pr_repair_finalizer(client, reopened, wake)))
        scheduler.wake()
        await asyncio.wait_for(scheduler._dispatch_due(), 2)
        await asyncio.wait_for(asyncio.gather(*scheduler._tasks), 3)

    if scenario == "retry_after":
        import time

        before = time.time()

        def throttle(repo, number):
            reads.append("metadata")
            raise _error(GitHubApiOutcome.SECONDARY_THROTTLED, retry_after=7500)

        client.get_pull_request_metadata_strict.side_effect = throttle
        await turn()
        delayed = pending.get(identity)
        assert delayed.reason is PendingReason.THROTTLED and delayed.throttle_attempts == 1
        assert before + 7500 <= delayed.not_before <= time.time() + 7500
        local = candidate
        assert jobs.record_effect(claim, "commit", "completed", finalizer._evidence(artifact_id=artifact.artifact_id, expected_parents=[head], candidate_sha=candidate))
        await deliver("throttled")
        engine._wake_pending_work.assert_not_called()
        await turn()
        assert pending.get(identity) == delayed
        client.get_pull_request_metadata_strict.assert_called_once_with("owner/repo", 7)
        assert reads == ["identity", "metadata"]
        commits.assert_not_called()
        pushes.assert_not_called()
        wake.assert_not_called()
        return
    if scenario == "governor":
        context = GitHubRequestContext("operation", "attempt", "test", "https://api.github.com", "GET", "read", "/repos/{owner}/{repo}")

        def defer(repo, number):
            reads.append("metadata")
            raise GitHubRequestDeferred(context, "cooldown", retry_at=now + 7200)

        client.get_pull_request_metadata_strict.side_effect = defer
        await turn()
        client.get_pull_request_metadata_strict.assert_called_once_with("owner/repo", 7)
        assert pending.get(identity).not_before == now + 7200
        refusal = retry()
        assert refusal.exit_code == 1 and "not eligible" in refusal.output
        assert pending.get(identity).not_before == now + 7200
        commits.assert_not_called()
        pushes.assert_not_called()
        wake.assert_not_called()
        client.get_pull_request_metadata_strict.side_effect = target
        now += 7199
        await turn()
        assert reads == ["identity", "metadata"]
        reads.clear()
        now += 1
    if scenario in {"ambiguous", "candidate", "receipt", "missing", "contested", "attribution"}:
        for interval in (1, 2):
            await turn()
            held = pending.get(identity)
            assert held.not_before == now + 3600
            assert held.reason is PendingReason.COMMIT_PROOF
            assert held.last_error == "indeterminate_local_commit"
            assert held.unfinished_effects == (LOCAL_PR_REPAIR_FINALIZATION_EFFECT,)
            assert held.throttle_attempts == 0
            now += 3599
            for event in range(2):
                await deliver(f"early-{interval}-{event}")
                await turn()
            engine._wake_pending_work.assert_not_called()
            assert pending.get(identity) == held
            assert reads == (["identity"] * interval if scenario == "attribution" else [])
            assert jobs.get(key[0]) == initial
            assert jobs.get_execution_result_artifact(*key) == artifact
            assert [jobs.get_effect_strict(*key, name) for name in ("commit", "push", "ci_wake")] == effects
            commits.assert_not_called()
            pushes.assert_not_called()
            wake.assert_not_called()
            now += 1
        if scenario not in {"candidate", "receipt"}:
            return
        if scenario == "receipt":
            assert jobs.record_effect(claim, "commit", "completed", finalizer._evidence(artifact_id=artifact.artifact_id, expected_parents=[head], candidate_sha=candidate))
            await deliver("stale-receipt")
            engine._wake_pending_work.assert_not_called()
            assert pending.get(identity) == held
        local = candidate
        now -= 1
        if scenario == "receipt":
            await deliver("receipt")
            await deliver("receipt")
            engine._wake_pending_work.assert_called_once_with()
        else:
            accepted = retry()
            assert accepted.exit_code == 0, accepted.output
        assert pending.get(identity).not_before <= now
    await turn()
    first_guard = ["history", "metadata", "page", "metadata"]
    preparation = ["identity", "metadata", *first_guard, "metadata", "history", "metadata"]
    if scenario == "paused":
        assert reads == preparation
        assert pending.get(identity).reason is PendingReason.ADMISSION_DEFERRED
        assert jobs.get_effect_strict(*key, "commit") == prepared
        commits.assert_not_called()
        pushes.assert_not_called()
        wake.assert_not_called()
        return
    assert pending.get(identity) is None
    assert jobs.get(key[0]).state is LocalJobState.SETTLED
    if scenario == "stale":
        assert reads == ["identity", "metadata"]
        commits.assert_not_called()
        pushes.assert_not_called()
        wake.assert_not_called()
        return
    recovering = scenario in {"candidate", "receipt"}
    before_push = ["metadata", *first_guard] if recovering else [*preparation, "commit", "history", "metadata"]
    assert reads == [*before_push, "metadata", "push", "metadata"]
    assert commits.call_count == int(not recovering)
    pushes.assert_called_once()
    wake.assert_called_once_with("owner/repo", 7, candidate)
    assert rediscover_pr_repair_finalizations("owner/repo", jobs, pending) == ()
