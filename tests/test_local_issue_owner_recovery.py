"""Retained local results preserve exact ownership through controller death."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.execution_trace import get_trace_collector
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository, ImplementationSlotUnavailable
from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_job_finalizer import IssueJobFinalizer
from auto_coder.issue_job_workspace import IssueJobSource, IssueJobWorkspaceProducer
from auto_coder.local_job_handoff import LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore
from auto_coder.specification_repository import (
    ResolvedRepositoryIdentity,
    ResolvedSpecificationPair,
    SpecificationPairStore,
    specification_pair_identity,
)

from .test_dashboard_observability import _assert_required_stage_visible, _mounted_detail
from .test_issue_job_workspace import git, repository


@pytest.fixture
def retained_result(tmp_path: Path, monkeypatch, _use_real_commands, request):
    monkeypatch.setenv("HOME", str(tmp_path))
    git(tmp_path, "config", "--global", "user.email", "test@example.com")
    git(tmp_path, "config", "--global", "user.name", "Test")
    snapshot = {"number": 61, "title": "Retained implementation", "state": "open", "body": "## Objective\nUpdate the value.\n\n## Requirements\nREQ-001: Update value.txt.", "labels": []}
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts
    from tests.issue_execution_support import adopt_issue

    dependent = getattr(request, "param", None) == "dependent"
    if dependent:
        from auto_coder.managed_family import ManagedFamilyAuthority
        from tests.test_managed_family import FamilyNative

        pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity("owner/repo", 1, "main"), ResolvedRepositoryIdentity("owner/specifications", 2, "main"), "owner/specifications")
        family = FamilyNative(pair, 59, (60, 61), {61: (60,)})
        ManagedFamilyAuthority(family).submit("owner/repo", 59, "submit", pair=pair, groups=((60,), (61,)), capture_submission=True)
        family.issues[60]["state"] = "closed"
        admitted = adopt_issue("owner/repo", 61)
        family.api_for = admitted.github.api_for
        admitted.github = family
    else:
        admitted = adopt_issue("owner/repo", 61)
    github = MagicMock()
    snapshot.update(admitted.github.issues[61])
    admitted.github.issues[61] = snapshot
    for method in ("api_for", "get_issue_dispatch_snapshot_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict", "get_parent_issue_details_strict"):
        getattr(github, method).side_effect = getattr(admitted.github, method)

    github.find_pr_by_head_branch_strict.side_effect = lambda _repo, branch: {
        "number": 77,
        "head": {"ref": branch, "repo": {"full_name": "owner/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
        "body": "Closes #61",
    }
    engine = AutomationEngine(github, AutomationConfig())
    monkeypatch.setattr(engine, "_get_authoritative_parent_number", lambda *_: None)
    generation = engine._compute_implementation_generation("owner/repo", snapshot, None)
    slots = ImplementationSlotRepository("owner/repo", 1)
    owner = ImplementationOwner("issue", 61)
    execution = slots.start_execution(owner, generation=generation)
    assert execution is not None
    source, head = repository(tmp_path)
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(remote))
    git(source, "remote", "set-url", "origin", str(remote))
    git(source, "push", "origin", "main")
    store = LocalJobStore()
    engine.local_job_store = store
    identity = IssueAttemptIdentity("owner", "repo", 61, "attempt-61")
    guard = IssueDispatchGuard()
    claim = guard.reserve(identity, CandidateHandoff("codex", "local"))
    assert claim.admitted
    contract = ManagedImplementationContracts(github).resolve_attempt("owner/repo", 61, "attempt-61", incarnation=claim.claim_incarnation)
    pair = ResolvedSpecificationPair(
        ResolvedRepositoryIdentity("owner/repo", 1, "main"),
        ResolvedRepositoryIdentity("owner/specifications", 2, "main"),
        "owner/specifications",
    )
    SpecificationPairStore().bind(61, "attempt-61", pair)
    offered = store.offer_issue(
        LocalJobOffer(
            LocalJobKind.ISSUE_IMPLEMENTATION,
            "owner/repo",
            61,
            "attempt-61",
            "codex",
            contract.render(),
            execution,
            "owner/specifications",
            "main",
            specification_pair_identity=specification_pair_identity(pair),
            adopted_specification_id=contract.adoption.adoption_id,
        ),
        identity,
        guard,
    )
    assert offered is not None
    claim = store.claim(offered.job_id)
    assert claim is not None

    def implement(workspace, _prompt):
        (workspace / "value.txt").write_text("implemented\n")
        return "ACTION_SUMMARY: implemented and verified"

    if dependent:
        assert store.mark_provider_entered(claim)
    checkpoint = IssueJobWorkspaceProducer(store, tmp_path / "workspaces", slots).execute(claim, IssueJobSource("owner/repo", source, "main", "issue-61"), implement)
    if dependent:
        return engine, slots, store, store.get(checkpoint.job_id), family
    # Model an accepted create whose response was lost.  The later strict
    # lookup is reconciliation evidence, not attribution from metadata alone.
    current = store.get(checkpoint.job_id)
    assert current is not None
    assert store.record_effect(
        IssueJobFinalizer._claim(current),
        "pr_dispatch",
        "completed",
        "accepted:77",
    )
    return engine, slots, store, owner, execution, checkpoint, remote, snapshot


def test_dead_controller_execution_remains_owned_by_unsettled_job(retained_result, monkeypatch):
    _engine, slots, store, owner, execution, checkpoint, _remote, _snapshot = retained_result
    monkeypatch.setattr(slots, "_read_process_identity", lambda _: None)
    assert slots.reclaim_stale_executions() == ()
    assert slots.active_execution_ids(owner) == (execution,)
    assert slots.release_unbound_idle_owner(owner) is False
    assert store.get(checkpoint.job_id).state is LocalJobState.RESULT_RECORDED


@pytest.mark.parametrize("condition", ["missing", "changed_prose", "changed_contract", "replacement", "retired", "unreadable_contract"])
def test_retained_publication_restores_only_missing_current_owner(retained_result, condition):
    engine, slots, store, owner, execution, checkpoint, remote, snapshot = retained_result
    job = store.get(checkpoint.job_id)
    assert job is not None
    slots.release(owner)
    if condition == "changed_contract":
        from tests.issue_execution_support import adopt_issue

        adopt_issue("owner/repo", 61, document="## Objective\nDeliver outcome 61.\n\n## Requirements\nREQ-001: Preserve another property.\n", amend=True)
    elif condition == "changed_prose":
        snapshot["body"] += "\nREQ-002: Preserve another property."
    elif condition == "replacement":
        assert slots.reserve_new(owner)
    elif condition == "retired":
        slots._write_retired({job.owner_incarnation: {"kind": "issue", "number": 61, "incarnation": job.owner_incarnation, "generation": job.owner_generation}})
    elif condition == "unreadable_contract":
        engine.github.get_issue_dispatch_snapshot_strict.side_effect = TimeoutError("snapshot unavailable")
    traces = get_trace_collector()
    with traces.start_execution(repository="owner/repo", item_type="issue", item_number=61, origin="explicit-single-target", stage_id="issue.local-completion", label="retained result"):
        result = engine._resume_local_issue_publications("owner/repo", slots, job_id=job.job_id, origin="explicit-single-target")[0]
    events = [event for event in traces.get_snapshot(repository="owner/repo", item_type="issue", item_number=61).events if event.stage_id == "issue.local-publication-finalization" and event.facts.get("job_id") == job.job_id]
    restored = condition in {"missing", "changed_prose"}
    assert events[-1].facts["owner_restored"] is restored
    if restored:
        assert result.disposition == "published", result.diagnostic
        assert result.pr_number == 77
        assert slots.owner_incarnation(owner) == job.owner_incarnation
        assert slots.active_execution_ids(owner) == ()
        assert git(remote, "show", "issue-61:value.txt") == "implemented"
        assert store.get(job.job_id).state is LocalJobState.SETTLED
        with patch("auto_coder.dashboard.ui") as mock_ui:
            diagram = _mounted_detail(mock_ui, "issue", 61)
        _assert_required_stage_visible(diagram, "publication finalization")
        assert "outcome: completed" in diagram
    else:
        assert result.disposition == "pending"
        assert store.get(job.job_id).state is LocalJobState.RESULT_RECORDED
        assert git(remote, "branch", "--list", "issue-61") == ""


def test_unreadable_job_authority_does_not_reclaim_execution(retained_result, monkeypatch):
    _engine, slots, _store, _owner, _execution, _checkpoint, _remote, _snapshot = retained_result
    monkeypatch.setattr(slots, "_read_process_identity", lambda _: None)

    def unavailable(_store, _repository):
        raise OSError("durable authority unreadable")

    monkeypatch.setattr(LocalJobStore, "retained_execution_ids", unavailable)
    with pytest.raises(ImplementationSlotUnavailable, match="Cannot verify durable local execution responsibility"):
        slots.reclaim_stale_executions()


@pytest.mark.parametrize("retained_result", ["dependent"], indirect=True)
@pytest.mark.parametrize("fault", ["reopened", "unavailable"])
def test_prerequisite_change_after_output_does_not_block_exact_publication(retained_result, tmp_path, fault):
    from dataclasses import replace

    from auto_coder.issue_job_finalizer import PrCreationDefinitelyUnsent
    from auto_coder.issue_local_job import IssueLocalJobAdapter
    from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
    from auto_coder.managed_implementation_handoff import current_job_contract, revalidate_issue_provider

    engine, slots, store, job, native = retained_result
    repo = job.repository
    assert 60 in native.reads
    if fault == "reopened":
        native.issues[60]["state"] = "open"
    else:
        native.offline.add(60)
    adapter = IssueLocalJobAdapter(engine._issue_job_authorization_ports(), repo, store, slots, tmp_path)
    native.reads.clear()
    assert not adapter.authorize_provider_entry(job)
    assert native.reads[-1] == 60
    contracts = ManagedImplementationContracts(native)
    identity = IssueAttemptIdentity("owner", "repo", 61, "another")
    claim = IssueDispatchGuard().reserve(identity, CandidateHandoff("codex", "local"), authorize_new_attempt=True)
    assert claim.admitted
    native.reads.clear()
    with pytest.raises(ManagedContractUnavailable, match="family"):
        contracts.resolve_attempt(repo, 61, "another", incarnation=claim.claim_incarnation)
    assert native.reads == [60]
    native.reads.clear()
    with pytest.raises(ManagedContractUnavailable):
        contracts.resolve_attempt(repo, 61, "another", incarnation=claim.claim_incarnation, for_start=False)
    with pytest.raises(ManagedContractUnavailable):
        current_job_contract(native, replace(job, upstream_incarnation="other"))
    assert adapter.authorize_recovery(job)
    contract = current_job_contract(native, job)
    assert set(native.reads) == {61}
    native.reads.clear()
    with pytest.raises(ManagedContractUnavailable, match="family"):
        revalidate_issue_provider(native, repo, 61, contract, job.upstream_attempt, job.upstream_incarnation)
    assert native.reads == [60]
    native.reads.clear()
    assert contracts.admitted_baseline(repo, 61, cloud_owner=True) == contract.adoption
    offered = []

    def create(record, summary):
        assert current_job_contract(native, record) == contract
        assert revalidate_issue_provider(native, repo, 61, contract, record.upstream_attempt, record.upstream_incarnation, publication=True) == contract
        offered.append(record.job_id)
        raise PrCreationDefinitelyUnsent("stop before external publication")

    finalizer = IssueJobFinalizer(store, slots, lambda *_: None, create, specification_repository="owner/specifications", specification_branch="main", github=native)
    result = finalizer.finalize(job.job_id)
    assert result.disposition == "pending"
    assert offered == [job.job_id], result.diagnostic
    native.issues[61]["state"] = "closed"
    with pytest.raises(ManagedContractUnavailable, match="no longer open"):
        current_job_contract(native, job)
    assert set(native.reads) == {61}
