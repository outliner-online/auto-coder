"""Exercise the exact recovery CLI on an isolated submitted family."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_coder.cli import main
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
PAIR = ResolvedSpecificationPair(ResolvedRepositoryIdentity(REPO, 1, "main"), ResolvedRepositoryIdentity(SPEC, 2, "main"), SPEC)


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    return family(tmp_path, monkeypatch, 6217, 6227, HEAD, HEAD, RESULT)


def family(tmp_path, monkeypatch, issue, number, baseline, head, result, *, publication=False):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.merge_operation_state._DEFAULT_STORE", None)
    members = (issue, issue + 1, issue + 2, issue + 3)
    native = FamilyNative(PAIR, 6216, members, {n: (issue,) for n in members[1:]})
    work = WorkStateStore()
    plan = ManagedFamilyAuthority(native, store=ManagedFamilyStore(work)).submit(REPO, 6216, "submit", pair=PAIR, groups=(members,), capture_submission=True)

    def publish(repo, branch, purpose, issues, attempt, pr):
        ledger = WorkflowPrBindingRepository(repo)
        group = dict(family_issue=6216, member_family_issues=tuple((n, 6216) for n in members)) if repo == SPEC else {}
        role = ledger.reserve(target_branch="main", head_repository=repo, head_ref=branch, purpose=purpose, members=issues, publication_attempt=attempt, implementation_repository=REPO, specification_repository=SPEC, specification_branch="main", **group)
        return ledger.confirm(role.binding.binding_id, pr, repository=repo, target_branch="main", head_repository=repo, head_ref=branch, implementation_adoption=work.work(REPO, issue).adopted.adoption_id if publication and repo == REPO else "").binding

    spec = publish(SPEC, "spec", WorkflowPrPurpose.SPECIFICATION, members, plan.group_attempt(members), 41)
    work.register(spec, PAIR, {n: work.work(REPO, n).generation for n in members})
    inputs = CandidateIdentity(spec.binding_id, specification_pair_identity(PAIR), SPEC, 41, COMMIT, BASE, "review", "receipt", tuple((n, plan.member(n).objective, plan.member(n).source_identity) for n in members), "digest", "family")
    ticket = CandidateTicket(inputs, 1)
    work.authorize(spec.binding_id, ticket, {n: "a" * 64 for n in members})
    work.adopt(spec.binding_id, ticket, COMMIT)
    role = publish(REPO, f"issue-{issue}-attempt-0", WorkflowPrPurpose.IMPLEMENTATION, (issue,), "job", number)
    work.retain_implementation_binding(role)
    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", lambda repo: native)
    ref = SpecificationArtifactReference(REPO, SPEC, issue, COMMIT, f"changes/{issue}.md")
    artifact = parse_specification_artifact(ref, (native.issues[issue]["body"] + f"\n## Requirements\nREQ-001: Deliver outcome {issue}.\n").encode())
    monkeypatch.setattr("auto_coder.managed_implementation_contract.read_native_implementation_artifact", lambda *_: artifact)
    contract = ManagedImplementationContracts(native).current(REPO, issue)
    policy = product_merge_policy(native)
    if not publication:
        policy.verification._begin(contract, ProductRevision(REPO, issue, "main", baseline, BASE, number, role.binding_id), "ordinary")
    # Native closure clears the declared dependency even when PR settlement fails.
    native.issues[issue].update(state="closed", state_reason="completed")
    repo = {"full_name": REPO, "id": 1}
    native.pr = dict(
        number=number,
        merged_by={"login": "human", "type": "User"},
        state="closed",
        merged=True,
        merge_commit_sha=result,
        head=dict(repo=repo, ref=role.head_ref, sha=head),
        base=dict(repo=repo, ref="main", sha=BASE),
        body=f"Closes #{issue}\n" + contract.navigation(),
        merged_at="2026-12-20T14:23:16Z",
        updated_at="2026-12-20T14:23:16Z",
    )
    native.get_pull_request_metadata_strict = lambda *_: native.pr

    original = native.api_for

    def api(repo, **kwargs):
        response = original(repo, **kwargs)
        response.git = SimpleNamespace(get_ref=lambda *_: dict(ref="refs/heads/main", object=dict(type="commit", sha=result)))
        return response

    native.api_for = api
    return native, work


def invoke(*flags, **changes):
    options = dict(repo=REPO, issue=6217, pr=6227, target="main", head=HEAD, result=RESULT, expected_generation=3, expected_specification=COMMIT)
    options.update(changes)
    return CliRunner().invoke(main, ["management", "recover-external-delivery", *[f"--{key.replace('_', '-')}={value}" for key, value in options.items()], *flags])


def test_exact_recovery(recovery):
    native, work = recovery
    assert managed_family_gate(native, REPO, 6218).eligible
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
    from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, get_merge_operation_store
    from auto_coder.specification_work_state import FinalTarget

    native, work = recovery
    native.get_pr_details = lambda pr: pr
    native.pr.update(title="Deliver", user={"id": 1, "login": "owner"})
    if fault == "repository":
        native.pr["base"]["repo"]["id"] = 11
    elif fault == "base":
        native.pr["base"]["ref"] = "release"
    elif fault == "head":
        native.pr["head"]["ref"] = "unregistered"
    elif fault == "result":
        native.pr["merge_commit_sha"] = None
    elif fault == "spec":
        with sqlite3.connect(product_merge_policy(native).verification.path) as db:
            db.execute("UPDATE product_verifications SET artifact=replace(artifact,?,?)", (COMMIT, BASE))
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
    settlements = refresh(native, monkeypatch)
    after = work.work(REPO, 6217)
    if fault == "none":
        assert settlements and after.terminal.result_sha == RESULT
        assert managed_family_gate(native, REPO, 6218).eligible
    else:
        assert not settlements and before == after


FORMER = "fd9dbf99e1163d6fbd6e12bf9875f840cdbfa352"
FINAL = "d45762fb85da4f6cbe76f140e43ea3888c90954b"
MERGED = "8e598ef111287b93c9862310b1f84be590f8f269"


def corrected_cli(*flags):
    return invoke(*flags, issue=6220, pr=6230, head=FINAL, result=MERGED)


def refresh(native, monkeypatch, *, delivery=None, event=None):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.webhook_server import process_github_payload
    from tests.test_closed_product_invalidation import consume_invalidations, forbidden

    number = native.pr["number"]
    settlements = []
    if not delivery:
        monkeypatch.setattr("auto_coder.managed_work_settlement.reconcile_managed_delivery", lambda _, d: settlements.append(d))
    engine = AutomationEngine(native, AutomationConfig())
    engine._is_pr_author_allowed = lambda _: True
    engine._process_single_candidate = forbidden
    engine._schedule_pr_owner_reclamation = lambda *_: None
    payload = {"action": "closed", "number": number, "pull_request": native.pr}
    asyncio.run(process_github_payload("pull_request", payload, engine, REPO, delivery or event or f"merged-{number}", authenticated_delivery=True))
    consume_invalidations(engine, REPO)
    if delivery:
        assert engine.invalidations.pending_count(REPO) == 0
    return settlements


@pytest.mark.parametrize("publication,apply_first", [(False, False), (False, True), (True, False), (True, True)])
def test_changed_external_head_without_final_review(tmp_path, monkeypatch, publication, apply_first):
    from auto_coder.merge_operation_state import MergeOperationIdentity, get_merge_operation_store
    from auto_coder.specification_cleanup_state import CleanupStore

    native, work = family(tmp_path, monkeypatch, 6220, 6230, FORMER, FINAL, MERGED, publication=publication)
    native.get_pr_details = lambda pr: pr
    native.pr.update(title="Delivered", user={"id": 1, "login": "owner"}, body="Updated after integration", merged_at="2026-12-22T11:50:38Z", updated_at="2026-12-22T11:50:39Z", merged_by={"login": "integrator[bot]", "type": "Bot"})
    verification = product_merge_policy(native).verification.path
    original = None if publication else verification.read_bytes()
    assert managed_family_gate(native, REPO, 6221).eligible
    before = work.work(REPO, 6220)
    stale = invoke("--apply", issue=6220, pr=6230, head=FORMER, result=MERGED)
    assert stale.exit_code == 1 and "Observed product PR" in stale.output
    assert work.work(REPO, 6220) == before
    preview = corrected_cli()
    assert preview.exit_code == 0, preview.output
    assert not json.loads(preview.output)["recorded"] and work.work(REPO, 6220) == before
    if apply_first:
        run = corrected_cli("--apply", "--dependent", "6221")
        assert run.exit_code == 0, run.output
        receipt, gate = map(json.loads, run.output.splitlines())
        assert receipt["recorded"] and gate["admission"] == "eligible"

    # Exercise real downstream preparation, stopping at the remote planning boundary.
    def unavailable(*args):
        raise OSError("Planning repository offline")

    monkeypatch.setattr("auto_coder.specification_cleanup.workflow_repository_client", unavailable)
    monkeypatch.setattr("auto_coder.managed_work_settlement.workflow_repository_client", unavailable)
    refresh(native, monkeypatch, delivery="native-close")
    state = WorkStateStore(existing=True).work(REPO, 6220)
    assert state.generation == 4 and state.terminal.kind == "delivered"
    assert state.terminal.target.sha == FINAL and state.terminal.result_sha == MERGED
    assert state.terminal.adoption_id == before.adopted.adoption_id
    assert state.terminal.request_id == f"external-delivery:{state.terminal.target.binding_id}:3:{MERGED}"
    assert CleanupStore(work).by_work(REPO, 6220).terminal == state.terminal
    assert managed_family_gate(native, REPO, 6221).eligible
    refresh(native, monkeypatch, delivery="native-replay")
    assert work.work(REPO, 6220) == state
    assert json.loads(corrected_cli("--apply").output)["status"] == "already-delivered"
    assert work.merge_approval(REPO, 6230) is None
    assert get_merge_operation_store().get(MergeOperationIdentity("https://api.github.com", REPO, 6230)) is None
    assert (verification.read_bytes() if verification.exists() else None) == original


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("missing", "Missing adopted implementation evidence"),
        ("missing-role", "No matching available adopted product work"),
        ("retired", "No matching confirmed product PR role"),
        ("superseded", "No matching confirmed product PR role"),
        ("foreign-pair", "No matching confirmed product PR role"),
        ("ambiguous", "Ambiguous implementation ownership"),
        ("wrong-adoption", "Retained implementation inputs differ"),
        ("wrong-binding", "Retained implementation inputs differ"),
        ("wrong-owner", "No matching confirmed product PR role"),
        ("wrong-publication", "Implementation publication belongs to another adoption"),
        ("off-target", "External result is outside"),
        ("changed-head", "Observed product PR"),
        ("changed-result", "Native integration changed"),
        ("changed-tip", "Product destination changed"),
        ("wrong-ancestor", "External result is outside"),
        ("missing-comparison", "External result is outside"),
    ],
)
def test_unattributable_external_merge(tmp_path, monkeypatch, fault, reason):
    native, work = family(tmp_path, monkeypatch, 6220, 6230, FORMER, FINAL, MERGED)
    native.get_pr_details = lambda pr: pr
    native.pr.update(title="Delivery", user={"id": 1, "login": "owner"})
    if fault in ("retired", "superseded"):
        ledger = WorkflowPrBindingRepository(REPO)
        retired = ledger.retire(work.retained_implementation_binding(REPO, 6230), superseded=fault == "superseded")
        assert retired.binding.state == ("withdrawn" if fault == "retired" else "superseded")
    elif fault in ("ambiguous", "wrong-owner", "wrong-publication", "foreign-pair", "missing-role"):
        path = WorkflowPrBindingRepository(REPO).path
        document = json.loads(path.read_text())
        role = next(iter(document["bindings"].values()))
        if fault == "ambiguous":
            document["bindings"]["peer"] = dict(role, pr_number=6231, binding_id="peer")
        elif fault == "foreign-pair":
            role["specification_repository"] = "other/spec"
        elif fault == "missing-role":
            document["bindings"].clear()
        elif fault == "wrong-publication":
            role["implementation_adoption"] = "other"
        else:
            role["members"] = [6221]
        path.write_text(json.dumps(document))
    elif fault in ("off-target", "changed-head", "changed-result", "changed-tip", "wrong-ancestor", "missing-comparison"):
        original = native.api_for

        def read_ref(*_):
            if fault == "changed-head":
                native.pr["head"]["sha"] = FORMER
            elif fault == "changed-result":
                native.pr["merge_commit_sha"] = BASE
            tip = BASE if fault in ("off-target", "wrong-ancestor", "missing-comparison") else MERGED
            if fault == "changed-tip":
                tip = next(native.tips, BASE)
            return dict(ref="refs/heads/main", object=dict(type="commit", sha=tip))

        def api(repo, **kwargs):
            response = original(repo, **kwargs)
            response.git.get_ref = read_ref
            response.repos.compare_commits = lambda *_: {} if fault == "missing-comparison" else dict(status="ahead" if fault == "wrong-ancestor" else "behind", merge_base_commit=dict(sha=BASE))
            return response

        native.api_for = api
    else:
        with sqlite3.connect(product_merge_policy(native).verification.path) as db:
            db.execute({"missing": "DELETE FROM product_verifications", "wrong-adoption": "UPDATE product_verifications SET adoption='other'", "wrong-binding": "UPDATE product_verifications SET target=json_set(target,'$.binding_id','other')"}[fault])
    before = work.work(REPO, 6220)

    def reset_native():
        native.pr["head"]["sha"] = FINAL
        native.pr["merge_commit_sha"] = MERGED
        native.tips = iter((MERGED, BASE))

    for flags in ((), ("--apply",)):
        reset_native()
        result = corrected_cli(*flags)
        assert result.exit_code == 1 and reason in result.output, result.output
    reset_native()
    refresh(native, monkeypatch)
    assert work.work(REPO, 6220) == before
    assert managed_family_gate(native, REPO, 6221).eligible


@pytest.mark.parametrize("conflict", [False, True])
def test_prior_approval_is_preserved_and_cannot_authorize_other_work(tmp_path, monkeypatch, conflict):
    from auto_coder.specification_work_state import FinalTarget, ProductMergeApproval

    native, work = family(tmp_path, monkeypatch, 6220, 6230, FORMER, FINAL, MERGED)
    state = work.work(REPO, 6220)
    binding = work.retained_implementation_binding(REPO, 6230)
    approved = FinalTarget("pr", REPO, "main", FORMER, 6230, "other" if conflict else binding, "historical")
    approval = ProductMergeApproval(6220, state.adopted.adoption_id, 3, approved, BASE, "retained")
    work.retain_merge_approval(approval)
    native.pr.update(body="", updated_at="2026-12-23T01:02:03Z")
    run = corrected_cli("--apply")
    after = work.work(REPO, 6220)
    if conflict:
        assert run.exit_code == 1 and "different work" in run.output
        assert after == state
    else:
        assert run.exit_code == 0, run.output
        assert after.terminal.target.sha == FINAL
        assert after.terminal.target.verification_id.startswith("external-delivery:")
    assert work.merge_approval(REPO, 6230) == approval


def test_preexisting_idle_operation_remains_unsent_on_external_delivery(recovery, monkeypatch):
    from auto_coder.merge_operation_state import MergeOperationIdentity, get_merge_operation_store

    native, work = recovery
    native.get_pr_details = lambda pr: pr
    native.pr.update(title="Delivered", user={"id": 1, "login": "owner"})
    identity = MergeOperationIdentity("https://api.github.com", REPO, 6227)
    operations = get_merge_operation_store()
    operations.get_or_create(identity, expected_head_sha=HEAD, merge_method="squash", approval_credential_role="role", reviewer_identity="", needs_approval=False)
    before = operations.get(identity)
    assert before is not None
    refresh(native, monkeypatch)
    assert work.work(REPO, 6217).terminal.result_sha == RESULT
    monkeypatch.setattr("auto_coder.merge_operation_state._DEFAULT_STORE", None)
    assert json.loads(invoke("--apply").output)["status"] == "already-delivered"
    assert get_merge_operation_store().get(identity) == before


def test_self_declared_pr_cannot_take_registered_work(recovery, monkeypatch):
    native, work = recovery
    before = work.work(REPO, 6217)
    native.get_pr_details = lambda pr: pr
    native.pr.update(number=9001, title="Closes #6217", user={"id": 1, "login": "owner"})
    assert invoke("--apply", pr=9001).exit_code == 1
    assert refresh(native, monkeypatch) == []
    assert work.work(REPO, 6217) == before
    assert work.retained_implementation_binding(REPO, 9001) is None
    assert managed_family_gate(native, REPO, 6218).eligible


@pytest.mark.parametrize("strategy", ["merge", "rebase", "squash"])
@pytest.mark.parametrize("entry", ["cli", "worker"])
def test_native_integration_history(tmp_path, monkeypatch, _use_real_commands, strategy, entry):
    from tests.test_specification_candidate_publication import git, make_repo

    path = tmp_path / "product"
    make_repo(path, REPO, "main")
    lines = [f"line {i}\n" for i in range(40)]

    def edit(index, text):
        lines_now = (path / "README.md").read_text().splitlines(keepends=True)
        lines_now[index] = text + "\n"
        (path / "README.md").write_text("".join(lines_now))
        git(path, "commit", "-am", text)

    (path / "README.md").write_text("".join(lines))
    git(path, "commit", "-am", "Shared base")
    base = git(path, "rev-parse", "HEAD")
    git(path, "switch", "-c", "issue-6217-attempt-0")
    edit(2, "Product change one")
    former = git(path, "rev-parse", "HEAD")
    edit(12, "Product change two")
    head = git(path, "rev-parse", "HEAD")
    git(path, "switch", "main")
    edit(35, "Independent destination change")
    advanced = git(path, "rev-parse", "HEAD")
    if strategy == "merge":
        git(path, "merge", "--no-ff", "-m", "Merged product changes", head)
    elif strategy == "rebase":
        git(path, "switch", "-c", "integration", head)
        git(path, "rebase", "main")
        git(path, "switch", "main")
        git(path, "merge", "--ff-only", "integration")
    else:
        git(path, "merge", "--squash", head)
        git(path, "commit", "-m", "Squashed product changes")
    result = git(path, "rev-parse", "HEAD")
    assert git(path, "rev-list", "--first-parent", "--count", f"{advanced}..{result}") == ("2" if strategy == "rebase" else "1")
    assert git(path, "merge-base", head, result) == (head if strategy == "merge" else base)
    assert git(path, "rev-parse", f"{head}:README.md") != git(path, "rev-parse", f"{result}:README.md")
    integrated = (path / "README.md").read_text().splitlines()
    assert (integrated[2], integrated[12], integrated[35]) == ("Product change one", "Product change two", "Independent destination change")
    edit(25, "Later destination change")
    tip = git(path, "rev-parse", "main")
    native, work = family(tmp_path, monkeypatch, 6217, 6227, former, head, result, publication=True)
    native.get_pr_details = lambda pr: pr
    native.pr.update(title="Integrated", user={"id": 1, "login": "owner"}, body="Updated after merge")
    native.pr["base"]["sha"] = advanced
    original = native.api_for
    comparisons = []

    def compare(owner, name, pair):
        earlier, later = pair.split("...")
        comparisons.append(pair)
        common = git(path, "merge-base", earlier, later)
        return {"status": "ahead" if common == earlier else "diverged", "merge_base_commit": {"sha": common}}

    def api(repo, **kwargs):
        response = original(repo, **kwargs)
        response.git.get_ref = lambda owner, name, ref: dict(ref="refs/" + ref, object=dict(type="commit", sha=git(path, "rev-parse", ref)))
        response.repos.compare_commits = compare
        return response

    native.api_for = api
    assert managed_family_gate(native, REPO, 6218).eligible
    if entry == "cli":
        preview = invoke(head=head, result=result)
        assert preview.exit_code == 0, preview.output
        assert not json.loads(preview.output)["recorded"]
        run = invoke("--apply", head=head, result=result)
        assert run.exit_code == 0, run.output
        assert json.loads(run.output)["status"] == "applied"
    else:
        assert refresh(native, monkeypatch)
    delivered = work.work(REPO, 6217)
    assert delivered.generation == 4 and delivered.terminal.target.sha == head and delivered.terminal.result_sha == result
    assert managed_family_gate(native, REPO, 6218).eligible
    assert json.loads(invoke("--apply", head=head, result=result).output)["status"] == "already-delivered"
    assert refresh(native, monkeypatch, event="replay") == [delivered.terminal]
    assert work.work(REPO, 6217) == delivered
    assert comparisons == [f"{result}...{tip}"] * (2 if entry == "cli" else 1)


@pytest.mark.parametrize("entry", ["cli", "worker"])
@pytest.mark.parametrize("phase", ["idle", "unsent", "rejected", "throttle", "running", "unknown", "deferred", "confirmed", "approval", "missing", "foreign", "race", "wrong-head", "missing-effect", "wrong-branch", "cancel"])
def test_prior_native_operation(tmp_path, monkeypatch, phase, entry):
    from auto_coder.merge_operation_state import ConfirmationSource, EffectName, EffectReceipt, MergeOperationIdentity, MergeOperationStore, OperationStatus, get_merge_operation_store
    from auto_coder.specification_work_state import FinalTarget, ProductMergeApproval

    native, work = family(tmp_path, monkeypatch, 6217, 6227, HEAD, FINAL, RESULT)
    native.get_pr_details = lambda pr: pr
    native.pr.update(title="Delivered", user={"id": 1, "login": "owner"}, body="")
    op = MergeOperationIdentity("https://api.github.com", REPO, 6227)
    store = get_merge_operation_store()
    before = work.work(REPO, 6217)
    binding = work.retained_implementation_binding(REPO, 6227)
    scope = f"implementation:{binding}"
    target = FinalTarget("pr", REPO, "main", HEAD, 6227, binding, "previous")
    approval = ProductMergeApproval(6217, before.adopted.adoption_id, before.generation, target, BASE, "retained")
    work.retain_merge_approval(approval)
    store.get_or_create(op, expected_head_sha=HEAD, merge_method="squash", approval_credential_role="role", reviewer_identity="", needs_approval=phase == "approval")
    effect = EffectName.APPROVAL if phase == "approval" else EffectName.MERGE
    if phase != "idle":
        claim = store.reserve_attempt(op, effect, attempt_scope="" if phase == "approval" else "implementation:other" if phase == "foreign" else scope)
        assert claim.granted
        args = (op, effect, claim.attempt_id, claim.generation)
        if phase in ("unsent", "missing", "foreign", "race", "wrong-head", "missing-effect", "wrong-branch", "cancel"):
            assert store.record_confirmed_unsent(*args)
        elif phase == "rejected":
            assert store.record_confirmed_rejected(*args)
        elif phase in ("throttle", "deferred"):
            assert store.defer_local(*args, is_real_throttle=phase == "throttle")
        elif phase == "unknown":
            assert store.record_delivery_unknown(*args)
        elif phase in ("confirmed", "approval"):
            assert store.record_confirmed_complete(*args, EffectReceipt(ConfirmationSource.OWN_RESPONSE, target_head_sha=HEAD, merge_commit_sha=BASE if phase == "confirmed" else "", review_id="1" if phase == "approval" else ""))
        if phase == "wrong-branch":
            native.pr["base"]["ref"] = "release"
        if phase == "wrong-head":
            with sqlite3.connect(store._db_path) as db:
                db.execute("UPDATE merge_operation_effect_attempts SET expected_head_sha=? WHERE attempt_id=?", (BASE, claim.attempt_id))
        if phase == "missing-effect":
            with sqlite3.connect(store._db_path) as db:
                db.execute("DELETE FROM merge_operation_effects WHERE effect_name='approval'")
        if phase == "missing":
            with sqlite3.connect(store._db_path) as db:
                db.execute("DELETE FROM merge_operation_effect_attempts WHERE attempt_id=?", (claim.attempt_id,))
        prior = store.get_attempt(op, effect, claim.generation, claim.attempt_id)
    original = store.get(op)
    if phase in ("race", "cancel"):
        api_for = native.api_for
        claims = []

        def api(*args, **kwargs):
            response = api_for(*args, **kwargs)
            if not claims:
                with ThreadPoolExecutor(1) as pool:
                    if phase == "race":
                        claims.append(pool.submit(MergeOperationStore(store._db_path).reserve_attempt, op, effect, attempt_scope=scope).result(timeout=10))
                    else:
                        claims.append(pool.submit(work.cancel, REPO, 6217, "stop", "cancel").result(timeout=10))
            return response

        native.api_for = api
    safe = phase in ("idle", "unsent", "rejected", "throttle")
    if entry == "cli":
        if safe:
            preview = invoke(head=FINAL)
            assert preview.exit_code == 0 and not json.loads(preview.output)["recorded"], preview.output
            assert store.get(op) == original and work.work(REPO, 6217) == before
        run = invoke("--apply", head=FINAL)
        assert run.exit_code == (0 if safe else 1), run.output
    else:
        assert bool(refresh(native, monkeypatch)) == safe
    after = work.work(REPO, 6217)
    assert work.merge_approval(REPO, 6227) == approval
    if phase != "idle":
        assert store.get_attempt(op, effect, claim.generation, claim.attempt_id) == prior
    if safe:
        assert after.terminal.target.sha == FINAL and after.terminal.result_sha == RESULT
        assert after.terminal.request_id.startswith("external-delivery:")
        assert managed_family_gate(native, REPO, 6218).eligible
        assert store.get(op).status is OperationStatus.SUPERSEDED and store.get(op).effects == original.effects
        assert not store.reserve_attempt(op, EffectName.MERGE, attempt_scope=scope).granted
        assert json.loads(invoke("--apply", head=FINAL).output)["status"] == "already-delivered"
    else:
        if phase == "cancel":
            assert after.terminal == claims[0] and after.terminal.kind == "cancelled"
        else:
            assert after == before and managed_family_gate(native, REPO, 6218).eligible
        if phase == "race":
            assert len(claims) == 1 and claims[0].granted and store.get(op) == claims[0].operation
        else:
            assert store.get(op) == original


def test_sender_waiting_on_external_commit_cannot_retry_old_head(recovery, monkeypatch):
    from threading import Event

    from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, MergeOperationStore, get_merge_operation_store

    native, work = recovery
    identity = MergeOperationIdentity("https://api.github.com", REPO, 6227)
    store = get_merge_operation_store()
    scope = f"implementation:{work.retained_implementation_binding(REPO, 6227)}"
    store.get_or_create(identity, expected_head_sha=FORMER, merge_method="squash", approval_credential_role="role", reviewer_identity="", needs_approval=False)
    prior = store.reserve_attempt(identity, EffectName.MERGE, attempt_scope=scope)
    assert store.record_confirmed_unsent(identity, EffectName.MERGE, prior.attempt_id, prior.generation)
    entered, resume, contending = Event(), Event(), Event()
    record = WorkStateStore.record_external_delivery

    def pause(self, *args, **kwargs):
        entered.set()
        assert resume.wait(10)
        return record(self, *args, **kwargs)

    class Sender(MergeOperationStore):
        def _connect(self):
            contending.set()
            return super()._connect()

    monkeypatch.setattr(WorkStateStore, "record_external_delivery", pause)
    expected = ExternalDelivery(REPO, 6217, 6227, HEAD, RESULT, "main", 3, COMMIT)
    with ThreadPoolExecutor(2) as pool:
        delivery = pool.submit(settle_external, product_merge_policy(native), expected, apply=True)
        try:
            assert entered.wait(10)
            sender = pool.submit(Sender(store._db_path).reserve_attempt, identity, EffectName.MERGE, attempt_scope=scope)
            assert contending.wait(10) and not sender.done()
        finally:
            resume.set()
        decision = delivery.result(timeout=10)
        assert not sender.result(timeout=10).granted
    assert work.work(REPO, 6217).terminal == decision and decision.result_sha == RESULT


@pytest.mark.parametrize("matching_release", [True, False])
def test_recovery_after_released_attempt_requires_original_target(tmp_path, monkeypatch, matching_release):
    from dataclasses import replace

    from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, get_merge_operation_store
    from auto_coder.specification_work_state import FinalTarget, ProductMergeApproval

    native, work = family(tmp_path, monkeypatch, 6217, 6227, HEAD, FINAL, RESULT)
    op = MergeOperationIdentity("https://api.github.com", REPO, 6227)
    store = get_merge_operation_store()
    binding = work.retained_implementation_binding(REPO, 6227)
    target = FinalTarget("pr", REPO, "main", HEAD, 6227, binding, "previous")
    approval = ProductMergeApproval(6217, work.work(REPO, 6217).adopted.adoption_id, 3, target, BASE, "retained")
    work.retain_merge_approval(approval)
    store.get_or_create(op, expected_head_sha=HEAD, merge_method="squash", approval_credential_role="role", reviewer_identity="", needs_approval=False)
    claim = store.reserve_attempt(op, EffectName.MERGE, attempt_scope=f"implementation:{binding}")
    request = product_merge_policy(native)._request(op, claim.generation, claim.attempt_id)
    reserved = work.reserve_final(REPO, 6217, approval.adoption, target if matching_release else replace(target, verification_id="different"), request)
    assert store.record_confirmed_unsent(op, EffectName.MERGE, claim.attempt_id, claim.generation)
    assert product_merge_policy(native).reconcile_finalization(reserved).state == "released"
    before = work.work(REPO, 6217)
    assert before.generation == 5 and before.reservation is None
    assert invoke("--apply", head=FINAL).exit_code == 1
    result = invoke("--apply", head=FINAL, expected_generation=5)
    assert work.merge_approval(REPO, 6227) == approval
    if matching_release:
        assert result.exit_code == 0 and work.work(REPO, 6217).terminal.target.sha == FINAL
    else:
        assert result.exit_code == 1 and "No released reservation" in result.output
        assert work.work(REPO, 6217) == before and store.get(op).status.value == "waiting"
