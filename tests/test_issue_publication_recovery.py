"""Controlled native API and real temporary Git recovery boundaries."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from auto_coder.cli_commands_pr_safety import pr_safety_group
from auto_coder.execution_trace import EventKind, get_trace_collector
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_job_finalizer import IssueJobFinalizer, PublicationPendingReason
from auto_coder.issue_publication_recovery import IssuePublicationRecovery
from auto_coder.local_job_handoff import LocalJobStore
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.util.gh_cache import GitHubClient

from .test_dashboard_observability import _assert_required_stage_visible, _mounted_detail
from .test_issue_job_finalizer import _completed_job, _finalizer, _pr_snapshot
from .test_issue_job_workspace import git


class NativeRecoveryFixture:
    """Read-only native REST fixture using the production GitHub readers."""

    _auth_provider = None
    expected_branch = "issue-41"
    issue_publication_operator_strict = GitHubClient.issue_publication_operator_strict
    get_issue_publication_pr_strict = GitHubClient.get_issue_publication_pr_strict
    get_pr_details = GitHubClient.get_pr_details

    def __init__(self, admitted, pr):
        self.admitted = admitted
        self.pr = pr
        self.expected_number = pr["number"]
        self.listed = [pr]
        self.permission = True
        self.native_reads = 0
        self.before_read = lambda: None
        self.users = SimpleNamespace(get_authenticated=lambda: {"login": "fixture-operator", "type": "User"})
        self.repos = SimpleNamespace(get=lambda *_: {"full_name": "owner/repo", "permissions": {"push": self.permission}})
        self.pulls = SimpleNamespace(list=self.list_prs, get=self.get_pr)

    def api_for(self, *_args, **kwargs):
        if kwargs.get("required_permissions") == {"contents": "read"}:
            return self.admitted.api_for(*_args, **kwargs)
        assert kwargs.get("extra_headers") == {"Cache-Control": "no-cache"}
        return self

    def __getattr__(self, name):
        return getattr(self.admitted, name)

    def list_prs(self, owner, repo, **kwargs):
        assert (owner, repo, kwargs) == ("owner", "repo", {"state": "open", "head": "owner:" + self.expected_branch, "per_page": 100, "page": 1})
        return copy.deepcopy(self.listed)

    def get_pr(self, owner, repo, number):
        assert (owner, repo, number) == ("owner", "repo", self.expected_number)
        self.native_reads += 1
        self.before_read()
        return copy.deepcopy(self.pr)


@pytest.fixture
def recovery_case(tmp_path, monkeypatch, _use_real_commands, request):
    _source, remote, store, slots, checkpoint = _completed_job(tmp_path, backend_name=getattr(request, "param", "codex"))
    workspace = checkpoint.workspace
    git(workspace, "add", "value.txt")
    git(workspace, "commit", "-m", "retained implementation")
    local = git(workspace, "rev-parse", "HEAD")
    record = store.get(checkpoint.job_id)
    tree = git(workspace, "rev-parse", "HEAD^{tree}")
    manual = git(workspace, "commit-tree", tree, "-p", record.source_commit, "-m", "authorized manual publication")
    assert local != manual
    git(workspace, "push", "origin", f"{manual}:refs/heads/{record.work_branch}")
    pr = _pr_snapshot(91, record.work_branch, 41)
    pr["state"] = "open"
    pr["head"]["sha"] = manual
    pr["body"] = "A manual recovery without controller markers or closing text"
    counts = {"push": 0, "create": 0, "model": 0}

    def forbidden(name):
        def call(*_args, **_kwargs):
            counts[name] += 1
            raise AssertionError(f"Recovery entered {name}")

        return call

    monkeypatch.setattr("auto_coder.issue_job_finalizer.git_push", forbidden("push"))
    monkeypatch.setattr("auto_coder.issue_processor.run_llm_noedit_prompt", forbidden("model"))
    finalizer = _finalizer(store, slots, lambda *_: pr, forbidden("create"))
    native = NativeRecoveryFixture(finalizer._github, pr)
    finalizer._github = native
    request = IssuePublicationRecovery(record.repository, record.job_id, 91, manual, record.source_commit, local, record.owner_incarnation, record.execution_incarnation, record.adopted_specification_id, "Authorize the exact manually published retained result")
    first = finalizer.finalize(record.job_id)
    assert first.pending_reason is PublicationPendingReason.REMOTE_HEAD_CONFLICT
    assert store.get_effect(record.job_id, record.execution_incarnation, "commit").evidence == local
    assert store.get_effect(record.job_id, record.execution_incarnation, "push") is None
    return SimpleNamespace(remote=remote, store=store, slots=slots, checkpoint=checkpoint, record=record, finalizer=finalizer, native=native, request=request, counts=counts, forbidden=forbidden)


def reopen(case):
    store = LocalJobStore(case.store.path)
    slots = ImplementationSlotRepository("owner/repo", 1, case.slots.storage_path, case.slots.retired_storage_path)
    finalizer = IssueJobFinalizer(store, slots, lambda *_: case.native.pr, case.forbidden("create"), github=case.native)
    return store, slots, finalizer


def assert_unowned(case):
    assert case.finalizer._binding_store("owner/repo").get_by_pr(91).binding is None
    assert next(owner for owner in case.slots.snapshot().owners if owner.owner == ImplementationOwner("issue", 41)).implementation_prs == ()
    assert case.counts == {"push": 0, "create": 0, "model": 0}
    assert git(case.remote, "rev-parse", "issue-41") == case.request.expected_head


def test_automatic_deferral_restart_then_explicit_recovery_and_ordinary_role(recovery_case):
    case = recovery_case
    store, slots, finalizer = reopen(case)
    assert finalizer.finalize(case.record.job_id).pending_reason is PublicationPendingReason.REMOTE_HEAD_CONFLICT
    assert_unowned(case)
    result = finalizer.recover_manual_publication(case.request)
    assert (result.disposition, result.pr_number) == ("published", 91), result.diagnostic
    receipt = store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, "operator_recovery")
    assert receipt.state == "completed"
    assert json.loads(receipt.evidence)["request"] == case.request.__dict__
    for effect in ("push", "pr_dispatch", "pr_precreate_candidate"):
        assert store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, effect) is None
    store, slots, finalizer = reopen(case)
    assert finalizer.finalize(case.record.job_id).disposition == "published"
    contracts = ManagedImplementationContracts(case.native)
    contracts.ledger_for = lambda _: finalizer._binding_store("owner/repo")
    role = contracts.product_role("owner/repo", 91, require_managed=True)
    assert (role.members, role.publication_attempt, role.purpose) == ((41,), case.record.job_id, "implementation")
    assert next(owner for owner in slots.snapshot().owners if owner.owner == ImplementationOwner("issue", 41)).implementation_prs == (91,)
    assert case.counts == {"push": 0, "create": 0, "model": 0}
    assert git(case.remote, "rev-parse", "issue-41") == case.request.expected_head


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository", "other/repo"),
        ("expected_head", "a" * 40),
        ("expected_parent", "b" * 40),
        ("expected_result", "c" * 40),
        ("expected_owner", "other-owner"),
        ("expected_execution", "other-execution"),
        ("expected_adoption", "other-adoption"),
        ("reason", ""),
    ],
)
def test_explicit_exact_authorization_mismatch(recovery_case, field, value):
    case = recovery_case
    result = case.finalizer.recover_manual_publication(replace(case.request, **{field: value}))
    assert result.disposition == "pending"
    assert case.store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, "operator_recovery") is None
    assert_unowned(case)


@pytest.mark.parametrize("negative", ["permission", "missing", "duplicate", "closed", "repository", "head_repository", "ref", "base", "head", "unavailable", "no_authentication", "installation", "no_permissions", "list_unavailable"])
def test_native_evidence_refusals(recovery_case, negative):
    case = recovery_case
    if negative == "permission":
        case.native.permission = False
    elif negative == "missing":
        case.native.listed = []
    elif negative == "duplicate":
        case.native.listed *= 2
    elif negative == "closed":
        case.native.pr["state"] = "closed"
    elif negative == "repository":
        case.native.pr["base"]["repo"]["full_name"] = "other/repo"
    elif negative == "head_repository":
        case.native.pr["head"]["repo"]["full_name"] = "other/repo"
    elif negative in {"ref", "base"}:
        case.native.pr["head" if negative == "ref" else "base"]["ref"] = "other"
    elif negative == "head":
        case.native.pr["head"]["sha"] = "a" * 40
    elif negative == "no_authentication":
        case.native.users.get_authenticated = lambda: (_ for _ in ()).throw(RuntimeError("authentication unavailable"))
    elif negative == "installation":
        case.native._auth_provider = object()
    elif negative == "no_permissions":
        case.native.repos.get = lambda *_: {"full_name": "owner/repo"}
    elif negative == "list_unavailable":
        case.native.pulls.list = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("native enumeration unavailable"))
    else:
        case.native.before_read = lambda: (_ for _ in ()).throw(RuntimeError("native unavailable"))
    result = case.finalizer.recover_manual_publication(case.request)
    assert result.disposition == "pending", result
    assert case.store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, "operator_recovery") is None
    assert_unowned(case)


def test_conflict_and_recovery_preserve_original_push_evidence(recovery_case):
    case = recovery_case
    claim = case.finalizer._claim(case.record)
    assert case.store.record_effect(claim, "push", "indeterminate", "original publication observation")
    before = case.store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, "push")
    assert case.finalizer.finalize(case.record.job_id).pending_reason is PublicationPendingReason.REMOTE_HEAD_CONFLICT
    assert case.store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, "push") == before
    assert case.finalizer.recover_manual_publication(case.request).disposition == "published"
    assert case.store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, "push") == before
    assert case.counts == {"push": 0, "create": 0, "model": 0}


@pytest.mark.parametrize("name,evidence", [("pr_dispatch", "accepted:92"), ("pr_dispatch", "reconciled:92"), ("pr", "92"), ("association", "92"), ("push", "a" * 40)])
@pytest.mark.parametrize("last_moment", [False, True])
def test_recovery_never_overwrites_contradictory_positive_receipt(recovery_case, name, evidence, last_moment):
    case = recovery_case
    claim = case.finalizer._claim(case.record)

    def record_conflict():
        if not last_moment or case.native.native_reads == 2:
            assert case.store.record_effect(claim, name, "completed", evidence)

    if last_moment:
        case.native.before_read = record_conflict
    else:
        record_conflict()
    result = case.finalizer.recover_manual_publication(case.request)
    assert result.disposition == "pending", result.diagnostic
    effect = case.store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, name)
    assert (effect.state, effect.evidence) == ("completed", evidence)
    assert_unowned(case)


@pytest.mark.parametrize("negative", ["wrong_tree", "wrong_parent", "merge_parent"])
def test_native_git_evidence_refusals(recovery_case, negative):
    case = recovery_case
    workspace = case.checkpoint.workspace
    tree = git(workspace, "rev-parse", f"{case.request.expected_result}^{{tree}}")
    parent = case.request.expected_parent
    if negative == "wrong_tree":
        tree = git(workspace, "rev-parse", f"{parent}^{{tree}}")
    elif negative == "wrong_parent":
        parent = case.request.expected_result
    args = ["commit-tree", tree, "-p", parent, "-m", "negative fixture"]
    if negative == "merge_parent":
        args += ["-p", case.request.expected_result]
    other = git(workspace, *args)
    git(case.remote, "fetch", str(workspace), other)
    git(case.remote, "update-ref", "refs/heads/issue-41", other)
    case.request = replace(case.request, expected_head=other)
    case.native.pr["head"]["sha"] = other
    result = case.finalizer.recover_manual_publication(case.request)
    assert result.disposition == "pending"
    assert "trees differ" in result.diagnostic if negative == "wrong_tree" else "direct parent" in result.diagnostic
    assert_unowned(case)


@pytest.mark.parametrize("after_receipt", [False, True])
def test_restart_on_each_side_of_authorization_receipt(recovery_case, monkeypatch, after_receipt):
    case = recovery_case
    original = case.store.claim_effect_intent_if_absent

    def interrupt(*args):
        if after_receipt:
            original(*args)
        raise SystemExit("controlled process loss")

    monkeypatch.setattr(case.store, "claim_effect_intent_if_absent", interrupt)
    with pytest.raises(SystemExit):
        case.finalizer.recover_manual_publication(case.request)
    assert_unowned(case)
    store, _, finalizer = reopen(case)
    result = finalizer.finalize(case.record.job_id)
    assert result.disposition == ("published" if after_receipt else "pending"), result.diagnostic
    assert (store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, "operator_recovery") is not None) is after_receipt
    assert case.counts == {"push": 0, "create": 0, "model": 0}


def test_last_moment_native_head_change_leaves_authorization_pending(recovery_case):
    case = recovery_case

    def change():
        if case.native.native_reads == 2:
            git(case.remote, "update-ref", "refs/heads/issue-41", case.request.expected_parent)

    case.native.before_read = change
    result = case.finalizer.recover_manual_publication(case.request)
    assert result.disposition == "pending"
    assert "before association" in result.diagnostic
    assert case.finalizer._binding_store("owner/repo").get_by_pr(91).binding is None
    assert case.store.get_effect_strict(case.record.job_id, case.record.execution_incarnation, "operator_recovery").state == "pending"
    _, _, finalizer = reopen(case)
    assert finalizer.finalize(case.record.job_id).disposition == "pending"
    assert case.counts == {"push": 0, "create": 0, "model": 0}


@pytest.mark.parametrize("authorized", [False, True])
def test_operator_entry_uses_authenticated_native_route(recovery_case, monkeypatch, authorized):
    case = recovery_case
    monkeypatch.setattr("auto_coder.cli_commands_pr_safety.get_github_token_or_fail", lambda _: "fixture-token")
    monkeypatch.setattr("auto_coder.cli_commands_pr_safety.GitHubClient", lambda **_: case.native)
    monkeypatch.setattr("auto_coder.local_job_handoff.LocalJobStore", lambda: case.store)

    class ConfiguredSlots(ImplementationSlotRepository):
        def __new__(cls, *_args):
            return case.slots

    monkeypatch.setattr("auto_coder.implementation_slots.ImplementationSlotRepository", ConfiguredSlots)
    monkeypatch.setattr("auto_coder.deployment_channel.validate_repository_ownership", lambda _: None)
    case.native.find_pr_by_head_branch_strict = lambda *_: case.native.pr
    case.native.permission = authorized
    collector = get_trace_collector()
    collector.clear()
    request = case.request
    args = ["recover-issue-publication", "--repo", request.repository, "--job", request.job_id, "--pr", "91"]
    for field in ("expected_head", "expected_parent", "expected_result", "expected_owner", "expected_execution", "expected_adoption", "reason"):
        args += ["--" + field.replace("_", "-"), getattr(request, field)]
    result = CliRunner().invoke(pr_safety_group, args)
    assert result.exit_code == (0 if authorized else 1), result.output
    if authorized:
        assert json.loads(result.output)["pr_number"] == 91
    else:
        assert "permission" in result.output
        assert_unowned(case)
    events = [event for event in collector.get_snapshot(repository="owner/repo", item_type="issue", item_number=41).events if event.stage_id == "issue.local-publication-finalization" and event.kind == EventKind.STAGE_RESULT]
    assert len(events) == 1
    assert events[0].outcome == ("completed" if authorized else "deferred")
    assert events[0].facts["manual_recovery"] is True
    assert events[0].facts["pending_reason"] == ("" if authorized else "recovery_unavailable")
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 41)
    _assert_required_stage_visible(diagram, "Manual Issue publication recovery")
    assert f"outcome: {'completed' if authorized else 'deferred'}" in diagram
    assert case.counts == {"push": 0, "create": 0, "model": 0}


def test_automatic_head_conflict_reaches_mounted_detail(recovery_case):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.automation_engine import AutomationEngine

    case = recovery_case
    engine = AutomationEngine(case.native, AutomationConfig(repo_name="owner/repo"))
    engine.local_job_store = case.store
    case.native.find_pr_by_head_branch_strict = lambda *_: case.native.pr
    collector = get_trace_collector()
    collector.clear()
    with collector.start_execution(repository="owner/repo", item_type="issue", item_number=41, origin="startup-recovery"):
        results = engine._get_issue_job_runtime("owner/repo", case.slots).finalize(job_id=case.record.job_id, origin="startup-recovery")
    assert results[0].pending_reason is PublicationPendingReason.REMOTE_HEAD_CONFLICT
    events = [event for event in collector.get_snapshot(repository="owner/repo", item_type="issue", item_number=41).events if event.stage_id == "issue.local-publication-finalization"]
    assert len(events) == 1 and events[0].outcome == "deferred"
    assert events[0].facts["pending_reason"] == "remote_head_conflict"
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 41)
    _assert_required_stage_visible(diagram, "publication finalization")
    assert "outcome: deferred" in diagram
    assert_unowned(case)


def test_push_race_returns_first_rejection_without_generic_repair(recovery_case, monkeypatch):
    from auto_coder.git_commit import git_push

    case = recovery_case
    git(case.remote, "update-ref", "-d", "refs/heads/issue-41")
    monkeypatch.setattr("auto_coder.git_branch.try_llm_commit_push", case.forbidden("model"))
    monkeypatch.setattr("auto_coder.git_branch.git_pull", case.forbidden("model"))

    def race(**kwargs):
        assert kwargs["recover_on_failure"] is False
        case.counts["push"] += 1
        git(case.remote, "update-ref", "refs/heads/issue-41", case.request.expected_head)
        return git_push(**kwargs)

    monkeypatch.setattr("auto_coder.issue_job_finalizer.git_push", race)
    result = case.finalizer.finalize(case.record.job_id)
    assert result.pending_reason is PublicationPendingReason.REMOTE_HEAD_CONFLICT
    assert case.counts == {"push": 1, "create": 0, "model": 0}
    assert git(case.remote, "rev-parse", "issue-41") == case.request.expected_head
    assert git(case.checkpoint.workspace, "rev-parse", "HEAD") == case.request.expected_result


@pytest.mark.parametrize("boundary", ["owner", "adoption", "receipt_unavailable", "receipt_conflict", "native_unavailable_after_receipt"])
def test_replay_does_not_restore_stale_or_unavailable_authority(recovery_case, monkeypatch, boundary):
    case = recovery_case
    original = case.store.claim_effect_intent_if_absent

    def interrupt(*args):
        original(*args)
        raise SystemExit("controlled loss after grant")

    monkeypatch.setattr(case.store, "claim_effect_intent_if_absent", interrupt)
    with pytest.raises(SystemExit):
        case.finalizer.recover_manual_publication(case.request)
    store, slots, finalizer = reopen(case)
    if boundary == "owner":
        monkeypatch.setattr(slots, "owner_incarnation", lambda _: "replacement")
    elif boundary == "adoption":
        monkeypatch.setattr("auto_coder.managed_implementation_handoff.current_job_contract", lambda *_: (_ for _ in ()).throw(ValueError("adoption changed")))
    elif boundary == "receipt_unavailable":
        original_get = store.get_effect_strict

        def unavailable(job, incarnation, name):
            if name == "operator_recovery":
                raise RuntimeError("receipt unavailable")
            return original_get(job, incarnation, name)

        monkeypatch.setattr(store, "get_effect_strict", unavailable)
    elif boundary == "receipt_conflict":
        assert store.record_effect(finalizer._claim(case.record), "operator_recovery", "pending", "{}")
    else:
        case.native.listed = []
    result = finalizer.finalize(case.record.job_id)
    assert result.disposition == "pending"
    assert_unowned(case)
