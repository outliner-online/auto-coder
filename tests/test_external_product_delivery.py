"""Exercise the exact recovery CLI on an isolated submitted family."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_coder.cli_commands_management import management_group
from auto_coder.external_product_delivery import ExternalDelivery, settle_external
from auto_coder.managed_family import ManagedFamilyAuthority, ManagedFamilyStore
from auto_coder.managed_family_admission import managed_family_gate
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.specification_artifact import SpecificationArtifactReference, parse_specification_artifact
from auto_coder.specification_candidate_state import CandidateIdentity, CandidateTicket
from auto_coder.specification_product_evidence import ProductRevision
from auto_coder.specification_product_merge import product_merge_policy
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, specification_pair_identity
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_managed_family import FamilyNative

REPO = "outliner-online/outliner"
SPEC = REPO + "-spec"
HEAD = "f8c9643d67a271267f297d949caa84317a4be22f"
RESULT = "78c8891510decf7dfe82614a198fd413b8410efb"
COMMIT = "e0649a71c6e826a6588f22610cf26e8bf8b09a80"
BASE = "505275b3831f144e48933cfc6f2198843483ecd1"
PARENT = "150c571853309abcab5f6759fb2bbeed03a51e3d"
PAIR = ResolvedSpecificationPair(ResolvedRepositoryIdentity(REPO, 1, "main"), ResolvedRepositoryIdentity(SPEC, 2, "main"), SPEC)


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.merge_operation_state._DEFAULT_STORE", None)
    members = (6217, 6218, 6219, 6220)
    native = FamilyNative(PAIR, 6216, members, {n: (6217,) for n in members[1:]})
    work = WorkStateStore()
    plan = ManagedFamilyAuthority(native, store=ManagedFamilyStore(work)).submit(REPO, 6216, "submit", pair=PAIR, groups=(members,), capture_submission=True)

    def publish(repo, branch, purpose, issues, attempt, pr):
        ledger = WorkflowPrBindingRepository(repo)
        group = dict(family_issue=6216, member_family_issues=tuple((n, 6216) for n in members)) if repo == SPEC else {}
        role = ledger.reserve(target_branch="main", head_repository=repo, head_ref=branch, purpose=purpose, members=issues, publication_attempt=attempt, implementation_repository=REPO, specification_repository=SPEC, specification_branch="main", **group)
        return ledger.confirm(role.binding.binding_id, pr, repository=repo, target_branch="main", head_repository=repo, head_ref=branch).binding

    spec = publish(SPEC, "spec", WorkflowPrPurpose.SPECIFICATION, members, plan.group_attempt(members), 41)
    work.register(spec, PAIR, {n: work.work(REPO, n).generation for n in members})
    inputs = CandidateIdentity(spec.binding_id, specification_pair_identity(PAIR), SPEC, 41, COMMIT, BASE, "review", "receipt", tuple((n, plan.member(n).objective, plan.member(n).source_identity) for n in members), "digest", "family")
    ticket = CandidateTicket(inputs, 1)
    work.authorize(spec.binding_id, ticket, {n: "a" * 64 for n in members})
    work.adopt(spec.binding_id, ticket, COMMIT)
    role = publish(REPO, "issue-6217-attempt-0", WorkflowPrPurpose.IMPLEMENTATION, (6217,), "job", 6227)
    work.retain_implementation_binding(role)
    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", lambda repo: native)
    ref = SpecificationArtifactReference(REPO, SPEC, 6217, COMMIT, "changes/6217.md")
    artifact = parse_specification_artifact(ref, (native.issues[6217]["body"] + "\n## Requirements\nREQ-001: Deliver outcome 6217.\n").encode())
    monkeypatch.setattr("auto_coder.managed_implementation_contract.read_native_implementation_artifact", lambda *_: artifact)
    contract = ManagedImplementationContracts(native).current(REPO, 6217)
    policy = product_merge_policy(native)
    policy.verification._begin(contract, ProductRevision(REPO, 6217, "main", HEAD, BASE, 6227, role.binding_id), "ordinary")
    native.issues[6217].update(state="closed", state_reason="completed")
    repo = {"full_name": REPO, "id": 1}
    native.pr = dict(
        number=6227,
        state="closed",
        merged=True,
        merge_commit_sha=RESULT,
        head=dict(repo=repo, ref=role.head_ref, sha=HEAD),
        base=dict(repo=repo, ref="main", sha=BASE),
        body="Closes #6217\n" + contract.navigation(),
        merged_at="2026-12-20T14:23:16Z",
        updated_at="2026-12-20T14:23:16Z",
        changed_files=1,
    )
    native.get_pull_request_metadata_strict = lambda *_: native.pr

    def compare(owner, name, pair):
        return {
            BASE + "..." + PARENT: dict(status="ahead", merge_base_commit=dict(sha=BASE)),
            PARENT + "..." + HEAD: dict(status="diverged", merge_base_commit=dict(sha=BASE), files=[dict(filename="server.ts", status="modified", sha="c" * 40)]),
            PARENT + "..." + RESULT: dict(merge_base_commit=dict(sha=PARENT), files=[dict(filename="server.ts", status="modified", sha="c" * 40)]),
        }[pair]

    original = native.api_for

    def api(repo, **kwargs):
        response = original(repo, **kwargs)
        response.git = SimpleNamespace(get_ref=lambda *_: dict(ref="refs/heads/main", object=dict(type="commit", sha=RESULT)), get_commit=lambda *_: dict(sha=RESULT, parents=[dict(sha=PARENT)]))
        response.repos.compare_commits = compare
        return response

    native.api_for = api
    return native, work


def invoke(*flags, **changes):
    options = dict(repo=REPO, issue=6217, pr=6227, target="main", head=HEAD, result=RESULT, expected_generation=3, expected_specification=COMMIT)
    options.update(changes)
    return CliRunner().invoke(management_group, ["recover-external-delivery", *[f"--{key.replace('_', '-')}={value}" for key, value in options.items()], *flags])


def test_exact_recovery(recovery):
    native, work = recovery
    assert not managed_family_gate(native, REPO, 6218).eligible
    before = work.path.read_bytes()
    run = invoke()
    assert run.exit_code == 0, run.output
    assert json.loads(run.output)["recorded"] is False
    assert work.path.read_bytes() == before
    neighbor = work.work(REPO, 6218)
    run = invoke("--apply", "--dependent", "6218")
    assert run.exit_code == 0, run.output
    receipt, gate = map(json.loads, run.output.splitlines())
    assert receipt["status"] == "applied" and receipt["recorded"]
    assert gate["admission"] == "eligible" and managed_family_gate(native, REPO, 6218).eligible
    assert work.work(REPO, 6218) == neighbor
    assert work.merge_approval(REPO, 6227) is None
    assert json.loads(invoke("--apply").output)["status"] == "already-delivered"
    assert work.work(REPO, 6217).generation == 4
    assert invoke("--apply", result=BASE).exit_code == 1


@pytest.mark.parametrize("change", [dict(repo="other/outliner"), dict(pr=6228), dict(issue=6218), dict(head=BASE), dict(result=BASE), dict(target="other"), dict(expected_generation=2), dict(expected_specification=BASE)])
def test_refuse_wrong_tuple(recovery, change):
    _, work = recovery
    before = work.path.read_bytes()
    assert invoke("--apply", **change).exit_code == 1
    assert work.path.read_bytes() == before


def test_racing_recovery(recovery):
    native, work = recovery
    expected = ExternalDelivery(REPO, 6217, 6227, HEAD, RESULT, "main", 3, COMMIT)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: settle_external(product_merge_policy(native), expected, apply=True), range(2)))
    assert results[0] == results[1] == work.work(REPO, 6217).terminal


@pytest.mark.parametrize("fault", ["none", "repository", "base", "head", "result", "spec", "closed", "unresolved", "cancelled", "reserved"])
def test_ordinary_external_invalidation(recovery, monkeypatch, fault):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.entity_invalidation import EntityIdentity
    from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, get_merge_operation_store
    from auto_coder.specification_work_state import FinalTarget
    from tests.test_closed_product_invalidation import consume_invalidations, forbidden

    native, work = recovery
    native.get_pr_details = lambda pr: pr
    native.pr.update(title="Deliver", user={"id": 1, "login": "owner"})
    if fault == "repository":
        native.pr["base"]["repo"]["id"] = 11
    elif fault == "base":
        native.pr["base"]["ref"] = "release"
    elif fault == "head":
        native.pr["head"]["sha"] = BASE
    elif fault == "result":
        native.pr["merge_commit_sha"] = PARENT
    elif fault == "spec":
        native.pr["body"] = native.pr["body"].replace(COMMIT, BASE)
    elif fault == "closed":
        native.pr["merged"] = False
    elif fault == "cancelled":
        work.cancel(REPO, 6217, "stop", "owner cancellation")
    elif fault == "reserved":
        work.reserve_final(REPO, 6217, work.work(REPO, 6217).adopted.adoption_id, FinalTarget("no_change", REPO, "main", HEAD, verification_id="other"), "other")
    elif fault == "unresolved":
        ops = get_merge_operation_store()
        op = MergeOperationIdentity("https://api.github.com", REPO, 6227)
        ops.get_or_create(op, expected_head_sha=HEAD, merge_method="squash", approval_credential_role="role", reviewer_identity="", needs_approval=False)
        ops.reserve_attempt(op, EffectName.MERGE)
        ops.recover_after_restart()
    before = work.work(REPO, 6217)
    if fault != "none":
        assert invoke("--apply").exit_code == 1
        assert work.work(REPO, 6217) == before
    settlements = []
    monkeypatch.setattr("auto_coder.managed_work_settlement.reconcile_managed_delivery", lambda _, d: settlements.append(d))
    engine = AutomationEngine(native, AutomationConfig())
    engine._is_pr_author_allowed = lambda _: True
    engine._process_single_candidate = forbidden
    engine._schedule_pr_owner_reclamation = lambda *_: None
    engine.invalidations.invalidate(EntityIdentity(REPO, "pr", 6227), "merged-6227")
    consume_invalidations(engine, REPO)
    after = work.work(REPO, 6217)
    if fault == "none":
        assert settlements and after.terminal.result_sha == RESULT
        assert managed_family_gate(native, REPO, 6218).eligible
    else:
        assert not settlements and before == after
