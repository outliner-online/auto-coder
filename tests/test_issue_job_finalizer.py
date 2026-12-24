from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import auto_coder.issue_job_finalizer as finalizer_module
from auto_coder.automation_config import AutomationConfig
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_job_finalizer import IssueJobFinalizer, PrCreationDefinitelyUnsent, PrCreationEvidence
from auto_coder.issue_job_workspace import IssueJobSource, IssueJobWorkspaceProducer
from auto_coder.issue_processor import _create_pr_for_issue
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore
from auto_coder.specification_repository import (
    ResolvedRepositoryIdentity,
    ResolvedSpecificationPair,
    SpecificationPairStore,
)
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrPurpose

from .test_issue_job_workspace import claim, git, repository


def admitted_job(repository, number, delegate=None):
    from tests.issue_execution_support import adopt_issue

    pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity(repository, 1, "main"), ResolvedRepositoryIdentity("owner/spec", 2, "planning"), "owner/spec")
    return adopt_issue(repository, number, pair=pair, delegate=delegate)


def publish_job(record, issue, summary, github, config, store):
    from contextlib import ExitStack
    from unittest.mock import patch

    from auto_coder.managed_implementation_handoff import current_job_contract

    native = admitted_job(record.repository, record.target_number).github
    with ExitStack() as scope:
        original_api = github.api_for
        scope.enter_context(patch.object(github, "api_for", side_effect=lambda repo, **kw: native.api_for(repo, **kw) if kw.get("required_permissions") == {"contents": "read"} else original_api(repo, **kw)))
        for method in ("get_issue_dispatch_snapshot_strict", "get_parent_issue_details_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict"):
            scope.enter_context(patch.object(github, method, side_effect=getattr(native, method)))
        return _create_pr_for_issue(
            record.repository,
            issue,
            record.work_branch,
            record.implementation_target_branch,
            summary,
            github,
            config,
            return_publication_evidence=True,
            publication_attempt=record.job_id,
            publication_ledger=IssueJobFinalizer.publication_ledger(record.repository, store),
            managed_contract=current_job_contract(github, record),
            implementation_attempt=record.upstream_attempt,
            implementation_incarnation=record.upstream_incarnation,
        )


def _finalizer(store, slots, lookup_pr, create_pr):
    from tests.issue_execution_support import AdmittedIssueNative

    jobs = store.discover_unsettled()
    number = jobs[0].target_number if jobs else getattr(store, "test_target", 41)
    pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity("owner/repo", 1, "main"), ResolvedRepositoryIdentity("owner/spec", 2, "planning"), "owner/spec")
    return IssueJobFinalizer(
        store,
        slots,
        lookup_pr,
        create_pr,
        specification_repository="owner/spec",
        specification_branch="planning",
        github=AdmittedIssueNative(pair, number),
    )


def _completed_job(
    tmp_path: Path,
    number: int = 41,
    *,
    tracked_ignored: bool = False,
    change: bool = True,
    specification_pair: bool = True,
    backend_name: str = "codex",
    destination: str = "main",
    work_branch: str = "",
    provider=None,
):
    source, head = repository(tmp_path)
    if tracked_ignored:
        context = source / ".auto-coder" / "context.md"
        context.parent.mkdir()
        context.write_text("tracked context\n")
        git(source, "add", ".auto-coder/context.md")
        source.joinpath(".gitignore").write_text(".auto-coder/\n")
        git(source, "add", ".gitignore")
    source.joinpath("baseline.txt").write_text("baseline\n", encoding="utf-8")
    git(source, "add", "baseline.txt")
    git(source, "commit", "-m", "add baseline")
    head = git(source, "rev-parse", "HEAD")
    remote = tmp_path / "publication.git"
    git(tmp_path, "init", "--bare", str(remote))
    git(source, "remote", "set-url", "origin", str(remote))
    git(source, "push", "origin", "main")
    if destination != "main":
        git(source, "push", "origin", f"main:refs/heads/{destination}")
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    from tests.issue_execution_support import adopt_issue

    pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity("owner/repo", 1, "main"), ResolvedRepositoryIdentity("owner/spec", 2, "planning"), "owner/spec")
    admitted = adopt_issue("owner/repo", number, pair=pair) if specification_pair else None
    store.test_target = number
    acquired = claim(
        store,
        number,
        specification_repository="owner/spec" if specification_pair else "",
        specification_branch="planning" if specification_pair else "",
        admitted_issue=admitted,
        backend_name=backend_name,
        runner_owner="fixture-runner" if provider else "",
        destination=destination,
    )
    if specification_pair:
        SpecificationPairStore().bind(
            number,
            f"attempt-{number}",
            ResolvedSpecificationPair(
                ResolvedRepositoryIdentity("owner/repo", 1, "main"),
                ResolvedRepositoryIdentity("owner/spec", 2, "planning"),
                "owner/spec",
            ),
        )
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json", tmp_path / "retired.json")
    assert slots.reserve_new(ImplementationOwner("issue", number))

    def edit(workspace: Path, _prompt: str) -> str:
        git(workspace, "config", "user.email", "test@example.com")
        git(workspace, "config", "user.name", "Test")
        if provider:
            return provider(store, store.get(acquired.record.job_id), workspace, _prompt)
        if change:
            (workspace / "value.txt").write_text("implemented\n", encoding="utf-8")
        if tracked_ignored:
            (workspace / ".auto-coder" / "context.md").write_text("updated tracked context\n")
            (workspace / ".auto-coder" / "runtime.txt").write_text("ignored runtime output\n")
        return "ACTION_SUMMARY: implemented exact result"

    assert store.mark_provider_entered(acquired)
    checkpoint = IssueJobWorkspaceProducer(store, tmp_path / "workspaces", slots).execute(acquired, IssueJobSource("owner/repo", source, destination, work_branch or f"issue-{number}"), edit)
    return source, remote, store, slots, checkpoint


def _pr_snapshot(number: int, branch: str, issue: int, *, base: str = "main") -> dict[str, object]:
    return {
        "number": number,
        "base": {"ref": base, "repo": {"full_name": "owner/repo"}},
        "head": {"ref": branch, "repo": {"full_name": "owner/repo"}},
        "body": f"Closes #{issue}",
    }


def test_tracked_ignored_context_is_published_without_ignored_runtime_output(tmp_path: Path, _use_real_commands) -> None:
    source, remote, store, slots, checkpoint = _completed_job(tmp_path, 46, tracked_ignored=True)
    observed = None

    def create(*_args) -> None:
        nonlocal observed
        observed = _pr_snapshot(93, checkpoint.work_branch, 46)

    result = _finalizer(store, slots, lambda *_: observed, create).finalize(checkpoint.job_id)

    assert result.disposition == "published", result.diagnostic
    assert git(remote, "show", "issue-46:.auto-coder/context.md") == "updated tracked context"
    assert git(remote, "show", "issue-46:value.txt") == "implemented"
    assert ".auto-coder/runtime.txt" not in git(remote, "ls-tree", "-r", "--name-only", "issue-46").splitlines()
    assert (source / ".auto-coder" / "context.md").read_text() == "tracked context\n"


def test_accepted_pr_create_receipt_is_reconciled_without_duplicate(tmp_path: Path, _use_real_commands) -> None:
    source, remote, store, slots, checkpoint = _completed_job(tmp_path)
    observed: dict[str, object] = {}
    creates = 0

    def lookup(_repository: str, branch: str):
        return observed.get(branch)

    def create(record, _summary: str) -> PrCreationEvidence:
        nonlocal creates
        creates += 1
        reserved = finalizer._binding_store(record.repository).get_active(record.target_number, WorkflowPrPurpose.IMPLEMENTATION)
        assert reserved.disposition is WorkflowBindingDisposition.RESERVED
        assert reserved.binding is not None
        assert (reserved.binding.specification_repository, reserved.binding.specification_branch) == (
            "owner/spec",
            "planning",
        )
        observed[record.work_branch] = _pr_snapshot(91, record.work_branch, record.target_number)
        return PrCreationEvidence("accepted", "provider accepted create", 91)

    finalizer = _finalizer(store, slots, lookup, create)
    result = finalizer.finalize(checkpoint.job_id)

    assert result.disposition == "published"
    assert result.pr_number == 91
    assert creates == 1
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "commit").state == "completed"  # type: ignore[union-attr]
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "push").state == "completed"  # type: ignore[union-attr]
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr").evidence == "91"  # type: ignore[union-attr]
    retained_binding = IssueJobFinalizer(LocalJobStore(store.path), slots, lookup, create)._binding_store("owner/repo").get_by_pr(91)
    assert retained_binding.binding is not None
    assert retained_binding.binding.implementation_adoption == store.get(checkpoint.job_id).adopted_specification_id != ""
    assert (
        retained_binding.binding.implementation_repository,
        retained_binding.binding.specification_repository,
        retained_binding.binding.specification_branch,
    ) == ("owner/repo", "owner/spec", "planning")
    assert subprocess.run(["git", "rev-parse", "--verify", "issue-41"], cwd=source, capture_output=True).returncode != 0
    assert git(remote, "rev-parse", "issue-41") == git(checkpoint.workspace, "rev-parse", "HEAD")
    assert finalizer.resume_all("owner/repo") == ()
    shutil.rmtree(checkpoint.workspace)
    replay = IssueJobFinalizer(LocalJobStore(store.path), slots, lookup, create).finalize(checkpoint.job_id)
    assert replay.disposition == "published"
    assert replay.pr_number == 91
    assert creates == 1


def test_restart_rejects_candidate_conflicting_with_accepted_receipt(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path)
    calls = 0

    def lookup(*_args):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        if calls == 2:
            raise TimeoutError("lookup unavailable after acceptance")
        return _pr_snapshot(92, checkpoint.work_branch, 41)

    def create(*_args):
        return PrCreationEvidence("accepted", pr_number=91)

    first = _finalizer(store, slots, lookup, create).finalize(checkpoint.job_id)
    reopened = LocalJobStore(store.path)
    finalizer = _finalizer(reopened, slots, lookup, create)
    replay = finalizer.finalize(checkpoint.job_id)

    assert first.disposition == "pending"
    assert replay.disposition == "pending"
    assert "contradicts the accepted provider receipt" in replay.diagnostic
    assert finalizer._binding_store("owner/repo").get_by_pr(92).binding is None
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 41))
    assert owner.implementation_prs == ()
    assert reopened.get(checkpoint.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING


def test_missing_specification_pair_blocks_before_pr_publication(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 54, specification_pair=False)
    lookups = 0
    creates = 0

    def lookup(*_args):
        nonlocal lookups
        lookups += 1
        return None

    def create(*_args):
        nonlocal creates
        creates += 1

    result = IssueJobFinalizer(store, slots, lookup, create).finalize(checkpoint.job_id)

    assert result.disposition == "pending"
    assert "no admitted specification and repository pair" in result.diagnostic
    assert lookups == creates == 0
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr_binding") is None
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 54))
    assert owner.implementation_prs == ()


def test_matching_preexisting_pr_without_create_evidence_is_not_claimed(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 53)
    existing = _pr_snapshot(153, checkpoint.work_branch, 53)
    creates = 0

    def create(*_args) -> None:
        nonlocal creates
        creates += 1

    finalizer = _finalizer(store, slots, lambda *_: existing, create)
    result = finalizer.finalize(checkpoint.job_id)

    assert result.disposition == "pending"
    assert "predates durable publication-attempt evidence" in result.diagnostic
    assert creates == 0
    binding = finalizer._binding_store("owner/repo").get_by_pr(153)
    assert binding.binding is None
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 53))  # type: ignore[union-attr]
    assert owner.implementation_prs == ()
    assert store.get(checkpoint.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING  # type: ignore[union-attr]
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr") is None
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "association") is None


def test_unfinished_publication_reopens_stores_without_repeating_push(tmp_path: Path, monkeypatch, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 44)
    original = store.get(checkpoint.job_id)
    assert original is not None and original.execution_incarnation
    real_push = finalizer_module.git_push
    pushes = 0

    def counted_push(**kwargs):
        nonlocal pushes
        pushes += 1
        return real_push(**kwargs)

    monkeypatch.setattr(finalizer_module, "git_push", counted_push)

    def unavailable_lookup(_repository: str, _branch: str):
        raise TimeoutError("GitHub unavailable after confirmed push")

    first = _finalizer(store, slots, unavailable_lookup, lambda *_args: None).finalize(checkpoint.job_id)
    retained = store.get(checkpoint.job_id)
    assert first.disposition == "pending"
    assert retained is not None and retained.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    assert retained.execution_incarnation == original.execution_incarnation
    assert pushes == 1

    reopened_store = LocalJobStore(store.path)
    reopened_slots = ImplementationSlotRepository(
        "owner/repo",
        1,
        slots.storage_path,
        slots.retired_storage_path,
    )
    observed: dict[str, object] = {}
    creates = 0

    def lookup(_repository: str, branch: str):
        return observed.get(branch)

    def create(record, _summary: str) -> None:
        nonlocal creates
        creates += 1
        observed[record.work_branch] = _pr_snapshot(94, record.work_branch, record.target_number)

    resumed = _finalizer(reopened_store, reopened_slots, lookup, create).resume_all("owner/repo")

    assert len(resumed) == 1
    assert resumed[0].job_id == checkpoint.job_id
    assert resumed[0].disposition == "published"
    assert resumed[0].pr_number == 94
    assert pushes == 1
    assert creates == 1
    settled = reopened_store.get(checkpoint.job_id)
    assert settled is not None and settled.execution_incarnation == original.execution_incarnation
    assert reopened_store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "push").state == "completed"  # type: ignore[union-attr]
    assert reopened_store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr").evidence == "94"  # type: ignore[union-attr]


def test_no_diff_without_product_verification_stays_pending_after_disposal(tmp_path: Path, _use_real_commands) -> None:
    _source, remote, store, slots, checkpoint = _completed_job(tmp_path, 47, change=False)

    def unexpected_publication(*_args):
        raise AssertionError("No-change jobs must not publish")

    finalizer = _finalizer(store, slots, unexpected_publication, unexpected_publication)
    assert finalizer.finalize(checkpoint.job_id).disposition == "pending"
    shutil.rmtree(checkpoint.workspace)
    assert finalizer.finalize(checkpoint.job_id).disposition == "pending"
    assert git(remote, "branch", "--list", "issue-47") == ""
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "push") is None


def test_settled_completed_job_without_publication_receipts_is_not_success(tmp_path: Path) -> None:
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    acquired = claim(store, 48, specification_repository="owner/spec", specification_branch="planning", admitted_issue=admitted_job("owner/repo", 48))
    artifact = store.persist_result_artifact(acquired, InvocationOutcome.COMPLETED, "ACTION_SUMMARY: implemented")
    assert artifact is not None
    assert store.record_result(acquired, InvocationOutcome.COMPLETED, artifact.artifact_id)
    assert store.mark_downstream_pending(acquired)
    assert store.settle(acquired, "pr:91")
    slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json", tmp_path / "retired.json")

    def unexpected_publication(*_args):
        raise AssertionError("Settled jobs must not repeat publication")

    result = _finalizer(store, slots, unexpected_publication, unexpected_publication).finalize(acquired.record.job_id)
    assert result.disposition == "pending"
    assert result.pr_number is None
    assert result.diagnostic == "settled job has no confirmed publication receipt"


def test_unconfirmed_push_stays_pending_and_replay_does_not_create_pr(tmp_path: Path, monkeypatch, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 42)
    calls = 0

    def failed_push(**_kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(success=False, stderr="network result unknown")

    monkeypatch.setattr("auto_coder.issue_job_finalizer.git_push", failed_push)
    finalizer = _finalizer(store, slots, lambda *_: None, lambda *_: (_ for _ in ()).throw(AssertionError("PR must not be created")))

    first = finalizer.finalize(checkpoint.job_id)
    second = _finalizer(LocalJobStore(store.path), slots, lambda *_: None, lambda *_: None).finalize(checkpoint.job_id)

    assert first.disposition == second.disposition == "pending"
    assert calls == 2
    assert store.get(checkpoint.job_id).invocation_outcome is InvocationOutcome.COMPLETED  # type: ignore[union-attr]
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "commit").state == "completed"  # type: ignore[union-attr]
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "push").state == "indeterminate"  # type: ignore[union-attr]
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr") is None


def test_cannot_fix_never_touches_git_or_publication(tmp_path: Path) -> None:
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    admitted = admitted_job("owner/repo", 43)
    acquired = claim(store, 43, specification_repository="owner/spec", specification_branch="planning", admitted_issue=admitted)
    artifact = store.persist_result_artifact(acquired, InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")
    assert artifact is not None
    assert store.record_result(acquired, InvocationOutcome.CANNOT_FIX, artifact.artifact_id)
    slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json", tmp_path / "retired.json")
    finalizer = _finalizer(store, slots, lambda *_: (_ for _ in ()).throw(AssertionError("lookup called")), lambda *_: None)

    result = finalizer.finalize(acquired.record.job_id)

    assert result.disposition == "cannot_fix"
    assert finalizer.finalize(acquired.record.job_id).disposition == "cannot_fix"
    assert store.get(acquired.record.job_id).state.value == "settled"  # type: ignore[union-attr]


@pytest.mark.parametrize("replacement", [False, True])
def test_failed_preparation_releases_only_transferred_execution(tmp_path: Path, replacement: bool) -> None:
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json", tmp_path / "retired.json")
    owner = ImplementationOwner("issue", 49)
    execution = slots.start_execution(owner, generation="generation")
    assert execution
    identity = IssueAttemptIdentity("owner", "repo", 49, "0")
    guard = IssueDispatchGuard(tmp_path / "dispatch.sqlite3")
    assert guard.reserve(identity, CandidateHandoff("codex", "local")).admitted
    admitted = admitted_job("owner/repo", 49)
    from auto_coder.specification_repository import specification_pair_identity

    offered = store.offer_issue(
        LocalJobOffer(
            LocalJobKind.ISSUE_IMPLEMENTATION,
            "owner/repo",
            49,
            "0",
            "codex",
            "implement",
            execution,
            specification_repository="owner/spec",
            specification_branch="planning",
            specification_pair_identity=specification_pair_identity(admitted.pair),
            adopted_specification_id=admitted.adoption.adoption_id,
        ),
        identity,
        guard,
    )
    assert offered is not None
    acquired = store.claim(offered.job_id)
    assert acquired is not None
    artifact = store.persist_result_artifact(acquired, InvocationOutcome.FAILED, "remote fetch failed")
    assert artifact is not None
    assert store.record_result(acquired, InvocationOutcome.FAILED, artifact.artifact_id)
    current = execution
    if replacement:
        slots.release(owner)
        current = slots.start_execution(owner, generation="replacement")
        assert current and current != execution

    def unexpected_publication(*_args):
        raise AssertionError("Failed preparation must not publish")

    result = _finalizer(store, slots, unexpected_publication, unexpected_publication).finalize(offered.job_id)
    assert result.disposition == "failed"
    assert slots.active_execution_ids(owner) == ((current,) if replacement else ())
    job = store.get(offered.job_id)
    assert job is not None
    assert job.state is LocalJobState.SETTLED
    assert not job.provider_entered
    assert job.workspace_path == job.owner_incarnation == ""
    assert store.get_effect(job.job_id, job.execution_incarnation, "push") is None


@pytest.mark.parametrize(("target", "closed_issue"), [(4, 41), (41, 4)])
def test_same_branch_pr_for_different_issue_is_not_attributed(
    tmp_path: Path,
    _use_real_commands,
    target: int,
    closed_issue: int,
) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, target)
    creates = 0

    def create(*_args) -> None:
        nonlocal creates
        creates += 1

    existing = {
        "number": 77,
        "head": {"ref": checkpoint.work_branch},
        "body": f"Closes #{closed_issue}",
    }
    result = _finalizer(store, slots, lambda *_: existing, create).finalize(checkpoint.job_id)

    assert result.disposition == "pending"
    assert result.pr_number is None
    assert creates == 0
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", target))  # type: ignore[union-attr]
    assert owner.implementation_prs == ()
    assert store.get(checkpoint.job_id).state.value == "downstream_effects_pending"  # type: ignore[union-attr]
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr").state == "indeterminate"  # type: ignore[union-attr]
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "association") is None


def test_restart_recovers_commit_created_before_its_checkpoint(tmp_path: Path, monkeypatch, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 44)
    git(checkpoint.workspace, "add", "-A")
    git(checkpoint.workspace, "commit", "-m", "controller commit before crash")
    existing = None

    def create(*_args) -> None:
        nonlocal existing
        existing = _pr_snapshot(92, checkpoint.work_branch, 44)

    monkeypatch.setattr("auto_coder.issue_job_finalizer.git_commit_with_retry", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not recommit")))

    result = _finalizer(LocalJobStore(store.path), slots, lambda *_: existing, create).finalize(checkpoint.job_id)

    assert result.disposition == "published"
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "commit").evidence == git(checkpoint.workspace, "rev-parse", "HEAD")  # type: ignore[union-attr]


def test_replacement_owner_fences_old_completed_job_before_git_effects(tmp_path: Path, monkeypatch, _use_real_commands) -> None:
    _source, remote, store, slots, checkpoint = _completed_job(tmp_path, 45)
    owner = ImplementationOwner("issue", 45)
    old_incarnation = slots.owner_incarnation(owner)
    slots.release(owner)
    assert slots.reserve_new(owner)
    assert slots.owner_incarnation(owner) != old_incarnation
    monkeypatch.setattr("auto_coder.issue_job_finalizer.git_commit_with_retry", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("stale job committed")))

    result = _finalizer(LocalJobStore(store.path), slots, lambda *_: None, lambda *_: (_ for _ in ()).throw(AssertionError("stale job created PR"))).finalize(checkpoint.job_id)

    assert result.disposition == "pending"
    assert "owner" in result.diagnostic
    assert subprocess.run(["git", "rev-parse", "--verify", checkpoint.work_branch], cwd=remote, capture_output=True).returncode != 0
    current = next(item for item in slots.snapshot().owners if item.owner == owner)  # type: ignore[union-attr]
    assert current.implementation_prs == ()
    assert store.get(checkpoint.job_id).state is LocalJobState.RESULT_RECORDED  # type: ignore[union-attr]


@pytest.mark.parametrize("mutation", ["untracked", "tracked", "mode", "symlink"])
def test_post_checkpoint_workspace_drift_is_rejected(tmp_path: Path, mutation: str, _use_real_commands) -> None:
    _source, remote, store, slots, checkpoint = _completed_job(tmp_path, 46)
    if mutation == "untracked":
        checkpoint.workspace.joinpath("later.txt").write_text("unconfirmed\n", encoding="utf-8")
    elif mutation == "tracked":
        checkpoint.workspace.joinpath("baseline.txt").write_text("unconfirmed\n", encoding="utf-8")
    elif mutation == "mode":
        checkpoint.workspace.joinpath("value.txt").chmod(0o755)
    else:
        checkpoint.workspace.joinpath("value.txt").unlink()
        checkpoint.workspace.joinpath("value.txt").symlink_to("AGENTS.md")

    result = _finalizer(store, slots, lambda *_: None, lambda *_: (_ for _ in ()).throw(AssertionError("drift published"))).finalize(checkpoint.job_id)

    assert result.disposition == "pending"
    assert "differs" in result.diagnostic
    assert subprocess.run(["git", "rev-parse", "--verify", checkpoint.work_branch], cwd=remote, capture_output=True).returncode != 0
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "commit") is None


def test_unknown_create_outcome_does_not_claim_matching_candidate_or_duplicate_create(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 47)
    creates = 0
    observed = None

    def create(*_args) -> None:
        nonlocal creates, observed
        creates += 1
        observed = _pr_snapshot(93, checkpoint.work_branch, 47)
        raise TimeoutError("response lost")

    first = _finalizer(store, slots, lambda *_: observed, create).finalize(checkpoint.job_id)
    replay = _finalizer(LocalJobStore(store.path), slots, lambda *_: observed, create).finalize(checkpoint.job_id)

    assert first.disposition == replay.disposition == "pending"
    assert creates == 1
    dispatch = store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr_dispatch")
    assert dispatch is not None
    assert dispatch.state == "indeterminate"
    candidate_effect = store.get_effect(
        checkpoint.job_id,
        checkpoint.execution_incarnation,
        "pr_candidate",
    )
    assert candidate_effect is not None
    assert candidate_effect.state == "indeterminate"
    assert candidate_effect.evidence == "PR #93 predates durable publication-attempt evidence and cannot be claimed"
    assert store.get(checkpoint.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING  # type: ignore[union-attr]
    binding = _finalizer(store, slots, lambda *_: observed, create)._binding_store("owner/repo").get_by_pr(93)
    assert binding.binding is None
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 47))
    assert owner.implementation_prs == ()


@pytest.mark.parametrize("failed_checkpoint", ("pr", "pr_dispatch"))
def test_publisher_is_not_entered_until_both_create_checkpoints_are_durable(
    tmp_path: Path,
    _use_real_commands,
    failed_checkpoint: str,
) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 152)
    creates = 0
    observed = None
    failed_once = False
    original_record_effect = store.record_effect

    def record_effect(claim, name, state, evidence=""):
        nonlocal failed_once
        if name == failed_checkpoint and state == "pending" and not failed_once:
            failed_once = True
            return False
        return original_record_effect(claim, name, state, evidence)

    store.record_effect = Mock(side_effect=record_effect)

    def create(record, _summary):
        nonlocal creates, observed
        creates += 1
        observed = _pr_snapshot(197, record.work_branch, record.target_number)
        return PrCreationEvidence("accepted", "provider accepted create", 197)

    first = _finalizer(store, slots, lambda *_: None, create).finalize(checkpoint.job_id)
    assert first.disposition == "pending"
    assert "checkpoint failed" in first.diagnostic
    assert creates == 0

    replay = _finalizer(store, slots, lambda *_: observed, create).finalize(checkpoint.job_id)

    assert replay.disposition == "published", replay.diagnostic
    assert replay.pr_number == 197
    assert creates == 1
    dispatch = store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr_dispatch")
    assert dispatch is not None and dispatch.state == "completed"


def test_restart_after_create_before_publisher_returns_reconciles_marker(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 151)
    observed = None
    creates = 0

    def create(record, _summary):
        nonlocal observed, creates
        creates += 1
        observed = _pr_snapshot(196, record.work_branch, 151)
        observed["body"] += "\n" + finalizer_module.publication_attempt_marker(record.job_id)
        raise SystemExit("process interrupted after provider acceptance")

    with pytest.raises(SystemExit):
        _finalizer(store, slots, lambda *_: observed, create).finalize(checkpoint.job_id)
    result = _finalizer(LocalJobStore(store.path), slots, lambda *_: observed, create).finalize(checkpoint.job_id)
    assert result.disposition == "published", result.diagnostic
    assert result.pr_number == 196
    assert creates == 1


def test_production_publisher_lost_receipt_reconciles_attempt_marked_pr(
    tmp_path: Path,
    monkeypatch,
    _use_real_commands,
) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 151)
    observed = None
    creates = 0
    github = Mock()
    github.find_pr_by_head_branch.return_value = None
    github.get_issue.return_value = {"number": 151, "title": "Issue"}
    api = Mock()

    def accepted_without_receipt(_owner, _repo, *, title, body, head, base):
        nonlocal observed, creates
        creates += 1
        observed = _pr_snapshot(196, head, 151, base=base)
        observed["body"] = body
        raise TimeoutError("provider accepted create but response was lost")

    api.pulls.create.side_effect = accepted_without_receipt
    monkeypatch.setattr("auto_coder.issue_processor.get_ghapi_client", lambda *_args: api)
    monkeypatch.setattr("auto_coder.issue_processor.get_commit_log", lambda **_kwargs: "")
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", lambda *_args: None)

    def publisher(record, summary):
        return publish_job(record, {"number": record.target_number, "title": "Issue", "body": ""}, summary, github, AutomationConfig(), store)

    result = _finalizer(store, slots, lambda *_: observed, publisher).finalize(checkpoint.job_id)
    replay = _finalizer(LocalJobStore(store.path), slots, lambda *_: observed, publisher).finalize(checkpoint.job_id)

    assert result.disposition == replay.disposition == "published"
    assert result.pr_number == replay.pr_number == 196
    assert creates == 1
    dispatch = store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr_dispatch")
    assert dispatch is not None
    assert (dispatch.state, dispatch.evidence) == ("completed", "reconciled:196")
    binding = _finalizer(store, slots, lambda *_: observed, publisher)._binding_store("owner/repo").get_by_pr(196)
    assert binding.disposition is WorkflowBindingDisposition.CONFIRMED
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 151))
    assert owner.implementation_prs == (196,)
    assert store.get(checkpoint.job_id).state is LocalJobState.SETTLED  # type: ignore[union-attr]


def test_production_publisher_lookup_failure_blocks_create_and_remains_retryable(
    tmp_path: Path,
    monkeypatch,
    _use_real_commands,
) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 153)
    observed = None
    api = Mock()
    lookup_api = Mock()
    lookup_api.pulls.list.side_effect = [RuntimeError("branch lookup unavailable"), []]
    github = GitHubClient("token")
    monkeypatch.setattr("auto_coder.util.gh_cache.get_ghapi_client", lambda *_args, **_kwargs: lookup_api)
    monkeypatch.setattr(github, "configured_controller_app_id", lambda *_args: None)
    monkeypatch.setattr(github, "api_for", lambda *_args, **_kwargs: api)
    monkeypatch.setattr(github, "get_pr_closing_issues", lambda *_args: [153])
    monkeypatch.setattr("auto_coder.issue_processor.get_commit_log", lambda **_kwargs: "")
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", lambda *_args: None)

    def accepted(_owner, _repo, *, title, body, head, base):
        nonlocal observed
        observed = _pr_snapshot(198, head, 153, base=base)
        observed["body"] = body
        return {"number": 198, "html_url": "https://github.com/owner/repo/pull/198"}

    api.pulls.create.side_effect = accepted

    def publisher(record, summary):
        return publish_job(record, {"number": record.target_number, "title": "Issue", "body": ""}, summary, github, AutomationConfig(), store)

    first = _finalizer(store, slots, lambda *_: observed, publisher).finalize(checkpoint.job_id)

    assert first.disposition == "pending"
    assert "definitely unsent" in first.diagnostic
    api.pulls.create.assert_not_called()
    failed_binding = _finalizer(store, slots, lambda *_: observed, publisher)._binding_store("owner/repo").get_by_pr(198)
    assert failed_binding.binding is None
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 153))
    assert owner.implementation_prs == ()

    replay = _finalizer(LocalJobStore(store.path), slots, lambda *_: observed, publisher).finalize(checkpoint.job_id)

    assert replay.disposition == "published", replay.diagnostic
    assert replay.pr_number == 198
    api.pulls.create.assert_called_once()
    assert lookup_api.pulls.list.call_count == 2


def test_accepted_create_receipt_reconciles_after_lookup_outage_without_duplicate_create(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 150)
    creates = 0
    lookups = 0

    def lookup(*_args):
        nonlocal lookups
        lookups += 1
        if lookups == 1:
            return None
        if lookups == 2:
            raise TimeoutError("lookup unavailable after accepted receipt")
        return _pr_snapshot(195, checkpoint.work_branch, 150)

    def create(*_args) -> PrCreationEvidence:
        nonlocal creates
        creates += 1
        return PrCreationEvidence("accepted", "provider accepted create", 195)

    first = _finalizer(store, slots, lookup, create).finalize(checkpoint.job_id)
    replay = _finalizer(LocalJobStore(store.path), slots, lookup, create).finalize(checkpoint.job_id)

    assert first.disposition == "pending"
    assert replay.disposition == "published"
    assert replay.pr_number == 195
    assert creates == 1
    dispatch = store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr_dispatch")
    assert dispatch is not None
    assert (dispatch.state, dispatch.evidence) == ("completed", "accepted:195")
    binding = _finalizer(store, slots, lookup, create)._binding_store("owner/repo").get_by_pr(195)
    assert binding.disposition is WorkflowBindingDisposition.CONFIRMED


def test_publisher_precreate_candidate_remains_unbound_after_restart(tmp_path: Path, monkeypatch, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 147)
    candidate = _pr_snapshot(193, checkpoint.work_branch, 147)
    lookups = 0
    github = Mock()
    github.find_pr_by_head_branch.return_value = candidate
    github.get_issue.return_value = {"number": 147, "title": "Issue"}
    api = Mock()
    monkeypatch.setattr("auto_coder.issue_processor.get_ghapi_client", lambda *_args: api)
    monkeypatch.setattr("auto_coder.issue_processor.get_commit_log", lambda **_kwargs: "")
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", lambda *_args: None)

    def lookup(*_args):
        nonlocal lookups
        lookups += 1
        return None if lookups == 1 else candidate

    def publisher(record, summary):
        return publish_job(record, {"number": record.target_number, "title": "Issue", "body": ""}, summary, github, AutomationConfig(), store)

    first = _finalizer(store, slots, lookup, publisher).finalize(checkpoint.job_id)
    second = _finalizer(LocalJobStore(store.path), slots, lambda *_: candidate, publisher).finalize(checkpoint.job_id)

    assert first.disposition == second.disposition == "pending"
    github.find_pr_by_head_branch.assert_called_once_with("owner/repo", checkpoint.work_branch)
    api.pulls.create.assert_not_called()
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 147))
    assert owner.implementation_prs == ()
    assert store.get(checkpoint.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING  # type: ignore[union-attr]
    assert _finalizer(store, slots, lambda *_: candidate, publisher)._binding_store("owner/repo").get_by_pr(193).binding is None


def test_publisher_failure_before_create_cannot_authorize_later_candidate(
    tmp_path: Path,
    monkeypatch,
    _use_real_commands,
) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 148)
    candidate = _pr_snapshot(194, checkpoint.work_branch, 148)
    github = Mock()
    github.find_pr_by_head_branch.return_value = None
    github.get_issue.return_value = {"number": 148, "title": "Issue"}
    monkeypatch.setattr(
        "auto_coder.issue_processor.get_ghapi_client",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("credentials unavailable")),
    )
    monkeypatch.setattr("auto_coder.issue_processor.get_commit_log", lambda **_kwargs: "")
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", lambda *_args: None)

    def publisher(record, summary):
        return publish_job(record, {"number": record.target_number, "title": "Issue", "body": ""}, summary, github, AutomationConfig(), store)

    first = _finalizer(store, slots, lambda *_: None, publisher).finalize(checkpoint.job_id)
    second = _finalizer(
        LocalJobStore(store.path),
        slots,
        lambda *_: candidate,
        publisher,
    ).finalize(checkpoint.job_id)

    assert first.disposition == second.disposition == "pending"
    dispatch = store.get_effect(
        checkpoint.job_id,
        checkpoint.execution_incarnation,
        "pr_dispatch",
    )
    assert dispatch is not None
    assert dispatch.state == "failed"
    assert "credentials unavailable" in dispatch.evidence
    pr_effect = store.get_effect(
        checkpoint.job_id,
        checkpoint.execution_incarnation,
        "pr",
    )
    assert pr_effect is not None
    assert pr_effect.state == "failed"
    assert store.get(checkpoint.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING  # type: ignore[union-attr]
    github.find_pr_by_head_branch.assert_called_once_with(
        "owner/repo",
        checkpoint.work_branch,
    )
    binding = _finalizer(store, slots, lambda *_: candidate, publisher)._binding_store("owner/repo").get_by_pr(194)
    assert binding.binding is None
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 148))
    assert owner.implementation_prs == ()


def test_retargeted_pr_does_not_confirm_binding_or_ownership(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 51)
    observed = None

    def create(*_args) -> None:
        nonlocal observed
        observed = _pr_snapshot(151, checkpoint.work_branch, 51, base="release")

    result = _finalizer(store, slots, lambda *_: observed, create).finalize(checkpoint.job_id)

    assert result.disposition == "pending"
    assert "conflicts with recorded implementation target" in result.diagnostic
    owner = next(item for item in slots.snapshot().owners if item.owner == ImplementationOwner("issue", 51))  # type: ignore[union-attr]
    assert owner.implementation_prs == ()
    binding = _finalizer(store, slots, lambda *_: observed, lambda *_: None)._binding_store("owner/repo").get_by_pr(151)
    assert binding.binding is None


def test_definitely_unsent_pr_creation_remains_retryable(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 52)
    calls = 0
    observed = None

    def lookup(*_args):
        return observed

    def create(*_args):
        nonlocal calls, observed
        calls += 1
        if calls == 1:
            raise PrCreationDefinitelyUnsent("credential unavailable before request")
        observed = _pr_snapshot(152, checkpoint.work_branch, 52)

    first = _finalizer(store, slots, lookup, create).finalize(checkpoint.job_id)
    second = _finalizer(LocalJobStore(store.path), slots, lookup, create).finalize(checkpoint.job_id)

    assert first.disposition == "pending"
    assert "definitely unsent" in first.diagnostic
    assert second.disposition == "published"
    assert second.pr_number == 152
    assert calls == 2


def test_pre_create_lookup_outage_does_not_permanently_fence_creation(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 48)
    creates = 0
    created = False

    def unavailable(*_args):
        raise RuntimeError("GitHub unavailable before create")

    first = _finalizer(store, slots, unavailable, lambda *_: (_ for _ in ()).throw(AssertionError("create called without lookup authority"))).finalize(checkpoint.job_id)

    def lookup(_repository: str, _branch: str):
        if created:
            return _pr_snapshot(94, checkpoint.work_branch, 48)
        return None

    def create(*_args) -> None:
        nonlocal creates, created
        creates += 1
        created = True

    resumed = _finalizer(LocalJobStore(store.path), slots, lookup, create).finalize(checkpoint.job_id)

    assert first.disposition == "pending"
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr_lookup").state == "indeterminate"  # type: ignore[union-attr]
    assert creates == 1
    assert resumed.disposition == "published"


def test_post_create_lookup_outage_fences_repeated_creation_and_matching_candidate(tmp_path: Path, _use_real_commands) -> None:
    _source, _remote, store, slots, checkpoint = _completed_job(tmp_path, 49)
    creates = 0
    lookup_calls = 0

    def lookup(_repository: str, _branch: str):
        nonlocal lookup_calls
        lookup_calls += 1
        if lookup_calls == 1:
            return None
        raise RuntimeError("response unavailable after create")

    def create(*_args) -> None:
        nonlocal creates
        creates += 1
        raise TimeoutError("provider accepted create but its response was lost")

    first = _finalizer(store, slots, lookup, create).finalize(checkpoint.job_id)
    second = _finalizer(LocalJobStore(store.path), slots, lambda *_: None, create).finalize(checkpoint.job_id)
    candidate = _pr_snapshot(149, checkpoint.work_branch, 49)
    recovered = _finalizer(LocalJobStore(store.path), slots, lambda *_: candidate, create).finalize(checkpoint.job_id)

    assert first.disposition == second.disposition == "pending"
    assert recovered.disposition == "pending"
    assert recovered.pr_number is None
    assert creates == 1
    assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr_dispatch").state == "indeterminate"  # type: ignore[union-attr]
    binding = _finalizer(store, slots, lambda *_: candidate, create)._binding_store("owner/repo").get_by_pr(149)
    assert binding.binding is None


def test_post_checkpoint_generated_cache_does_not_enter_publication(tmp_path: Path, _use_real_commands) -> None:
    _source, remote, store, slots, checkpoint = _completed_job(tmp_path, 48)
    generated = checkpoint.workspace / "node_modules" / "runtime.txt"
    generated.parent.mkdir()
    generated.write_text("unconfirmed generated output\n")
    existing = None

    def create(*_args) -> None:
        nonlocal existing
        existing = _pr_snapshot(94, checkpoint.work_branch, 48)

    result = _finalizer(store, slots, lambda *_: existing, create).finalize(checkpoint.job_id)

    assert result.disposition == "published"
    assert result.pr_number == 94
    assert git(remote, "show", f"{checkpoint.work_branch}:value.txt") == "implemented"
    assert "node_modules/runtime.txt" not in git(remote, "ls-tree", "-r", "--name-only", checkpoint.work_branch).splitlines()
    assert store.get(checkpoint.job_id).state is LocalJobState.SETTLED
