"""Management entry point with isolated production stores and a controlled GitHub boundary."""

import json
from dataclasses import replace

import pytest
from click.testing import CliRunner

from auto_coder.cli import main
from auto_coder.managed_family import ManagedFamilyAuthority, ManagedFamilyStore
from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, MergeOperationStore
from auto_coder.specification_candidate_publication import SpecificationCandidatePublisher
from auto_coder.specification_candidate_state import CandidateIdentity, CandidateStore
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, SpecificationPairStore, specification_pair_identity
from auto_coder.specification_work_state import InitialWithdrawal, SpecificationMergeAttempt, WorkConflict, WorkStateStore
from auto_coder.util.gh_cache import PullRequestMergeRoutes
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrMemberIdentity, WorkflowPrPurpose
from tests.test_managed_family import FamilyNative
from tests.test_managed_issue_projection import ProjectionGitHub

pytestmark = pytest.mark.usefixtures("_use_real_commands")
PRODUCT = "outliner-online/outliner"
SPEC = "outliner-online/outliner-spec"
PAIR = ResolvedSpecificationPair(ResolvedRepositoryIdentity(PRODUCT, 41, "main"), ResolvedRepositoryIdentity(SPEC, 42, "main"), SPEC)
HEAD = "3003247cb8ca62410fbe44c763f31bb923898797"
EVIDENCE = "owner-decision-6302"
REASON = "Owner replaced this standalone work with a separate family"
CANCEL = ["cancel-work", "--repo", PRODUCT, "--issue", "6302", "--request-id", "cancel-6302", "--reason", REASON]
WITHDRAW = ["--withdraw-spec-pr", "90", "--expected-head", HEAD, "--owner-evidence", EVIDENCE]


def invoke(*args):
    return CliRunner().invoke(main, ["management", *args])


class Native(FamilyNative):
    def __init__(self):
        super().__init__(PAIR, 6302)
        self.product = ProjectionGitHub(PRODUCT, 41, 6302)
        self.product.issue = self.issues[6302]
        self.routes = PullRequestMergeRoutes(SPEC, 90, HEAD, (), False, False)
        self.pr_reads = []
        self.before_read = lambda: None

    def api_for(self, repo, **kwargs):
        if "issues" in kwargs["required_permissions"]:
            return self.product.api_for(repo, **kwargs)
        return super().api_for(repo, **kwargs)

    def __getattr__(self, name):
        return getattr(self.product, name)

    def get_pr_merge_routes_strict(self, repo, number):
        assert (repo, number) == (SPEC, 90)
        return self.routes

    def get_pull_request_metadata_strict(self, repo, number):
        assert (repo, number) == (SPEC, 90)
        self.pr_reads.append((repo, number))
        self.before_read()
        return self.pr


@pytest.fixture
def published(monkeypatch, tmp_path):
    native = Native()
    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", lambda repo: native)
    native.operations = MergeOperationStore(tmp_path / "merges.sqlite3")
    monkeypatch.setattr("auto_coder.merge_operation_state._DEFAULT_STORE", native.operations)
    plan = ManagedFamilyAuthority(native).submit(PRODUCT, 6302, "submitted", pair=PAIR, capture_submission=True)
    attempt = plan.group_attempt((6302,))
    publisher = SpecificationCandidatePublisher(native)
    work = WorkStateStore()

    def reserve(**options):
        return publisher.reserve(PAIR, (WorkflowPrMemberIdentity(PRODUCT, 6302, None),), attempt, **options)

    op = work.register_intent(PAIR, (6302,), attempt, {6302: 1}, lambda: reserve(preview=True), lambda key: reserve(binding_id=key))
    CandidateStore().bind_source(specification_pair_identity(PAIR), attempt, (6302,), "a" * 40)
    ledger = WorkflowPrBindingRepository(SPEC)
    role = ledger.confirm(op.binding.binding_id, 90, repository=SPEC, target_branch="main", head_repository=SPEC, head_ref=op.binding.head_ref)
    assert role.disposition == WorkflowBindingDisposition.CONFIRMED
    native.binding = work.register(role.binding, PAIR, {6302: 2}).binding
    native.pr = {
        "number": 90,
        "state": "open",
        "merged": False,
        "head": {"ref": native.binding.head_ref, "repo": {"full_name": SPEC, "id": 42}, "sha": HEAD},
        "base": {"ref": "main", "repo": {"full_name": SPEC, "id": 42}, "sha": "b" * 40},
    }
    native.identity = MergeOperationIdentity("https://api.github.com", SPEC, 90)
    native.candidate = CandidateIdentity(native.binding.binding_id, specification_pair_identity(PAIR), SPEC, 90, HEAD, "a" * 40, "rev", "delivery", ((6302, plan.root.objective, plan.root.source_identity),), "review")
    return native


def test_management_cancels_exact_initial_and_registers_a_fresh_tracking_family(published):
    native = published
    binding = native.binding
    ticket = CandidateStore().observe(native.candidate)
    assert CandidateStore().record(ticket, "blocked", "Review correction needed")
    history = CandidateStore().history(binding.binding_id)
    original = ManagedFamilyStore().by_root(PRODUCT, 6302)
    assert invoke(*CANCEL).exit_code == 1
    assert WorkStateStore().work(PRODUCT, 6302).hold == binding.binding_id
    result = invoke(*CANCEL, *WITHDRAW)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert (report["status"], report["withdrawn_spec_pr"], report["withdrawn_head"], report["verified_product_delivery"], report["workflow_settled"]) == ("cancelled", 90, HEAD, False, True), report
    work = WorkStateStore(existing=True)
    state = work.work(PRODUCT, 6302)
    assert (state.generation, state.adopted, state.hold, state.reservation) == (4, None, None, None)
    assert (state.terminal.kind, state.terminal.request_id, state.terminal.reason) == ("cancelled", "cancel-6302", REASON)
    assert work.initial_withdrawal("cancel-6302") == (binding.binding_id, InitialWithdrawal(90, HEAD, EVIDENCE))
    assert work.specification(binding.binding_id).state == "withdrawn"
    assert work.specification_publications(PRODUCT, 6302) == (binding,)
    assert ManagedFamilyStore().by_root(PRODUCT, 6302) == original
    assert CandidateStore().history(binding.binding_id) == history
    assert work.history(PRODUCT, 6302) == ()
    assert WorkflowPrBindingRepository(SPEC).get_by_pr(90).binding.state == "withdrawn"
    assert WorkflowPrBindingRepository(SPEC).active_registered_planning_prs(PRODUCT) == ()
    assert native.pr["state"] == "open" and native.product.issue["state_reason"] == "not_planned"
    assert f"https://github.com/{SPEC}/pull/90" in native.product.comments[0]["body"]
    assert [row[0] for row in native.product.writes] == ["create", "close", "edit"]
    assert json.loads(invoke(*CANCEL, *WITHDRAW).stdout) == report
    for args in (CANCEL, CANCEL + WITHDRAW[:-1] + ["different"], CANCEL + WITHDRAW[:3] + ["b" * 40] + WITHDRAW[4:], CANCEL[:-1] + ["changed"] + WITHDRAW):
        assert invoke(*args).exit_code == 1
    assert native.pr_reads == [(SPEC, 90)]
    assert [row[0] for row in native.product.writes] == ["create", "close", "edit"]
    with pytest.raises(WorkConflict, match="no longer open"):
        work.authorize(binding.binding_id, ticket, {6302: "d" * 64})

    family = FamilyNative(PAIR, 6400, (6401, 6402), {6402: (6401,)})
    native.issues.update(family.issues)
    successor = ["register-successor", "--repo", PRODUCT, "--prior", "6302", "--issue", "6400", "--request-id", "next"]
    edge = invoke(*successor)
    assert edge.exit_code == 0, edge.output
    assert json.loads(edge.stdout)["terminal_request_id"] == "cancel-6302"
    assert WorkStateStore().successor_request("next").native_id == family.issues[6400]["id"]
    assert work.work(PRODUCT, 6400).generation == 1 and work.history(PRODUCT, 6400) == ()
    assert SpecificationPairStore().read(PRODUCT, 6400, "next") == PAIR
    plan = ManagedFamilyAuthority(family).submit(PRODUCT, 6400, "new-family", pair=PAIR, capture_submission=True)
    assert plan.tracking and plan.groups == ((6401, 6402),)
    assert plan.plan_id != original.plan_id
    assert json.loads(invoke(*successor).stdout) == json.loads(edge.stdout)
    assert work.work(PRODUCT, 6302) == state
    assert all(work.work(PRODUCT, n).adopted is None and not work.work(PRODUCT, n).terminal for n in (6400, 6401, 6402))
    assert [row[0] for row in native.product.writes] == ["create", "close", "edit", "edit"]


@pytest.mark.parametrize(
    "fault", ["partial", "blank", "short", "wrong-pr", "wrong-id", "fork", "base", "moved", "merged", "unknown", "queued", "auto", "route-head", "offline", "missing-role", "missing-source", "ready", "authorized", "possible", "running", "unknown-send", "approval-race", "collision"]
)
def test_ambiguous_or_conflicting_evidence_preserves_the_hold(published, fault):
    native = published
    key = native.binding.binding_id
    args = WITHDRAW.copy()
    work = WorkStateStore()
    if fault == "partial":
        args = args[:2]
    elif fault == "blank":
        args[-1] = " "
    elif fault == "short":
        args[3] = HEAD[:12]
    elif fault == "wrong-pr":
        args[1] = "91"
    elif fault == "wrong-id":
        native.issues[6302]["id"] += 1
    elif fault == "fork":
        native.pr["head"]["repo"]["id"] += 1
    elif fault == "base":
        native.pr["base"]["ref"] = "other"
    elif fault == "moved":
        native.pr["head"]["sha"] = "b" * 40
    elif fault == "merged":
        native.pr.update(state="closed", merged=True)
    elif fault == "unknown":
        del native.pr["merged"]
    elif fault == "queued":
        native.routes = replace(native.routes, queued=True)
    elif fault == "auto":
        native.routes = replace(native.routes, auto_merge=True)
    elif fault == "route-head":
        native.routes = replace(native.routes, head_sha="b" * 40)
    elif fault == "offline":
        native.offline.add(6302)
    elif fault == "missing-role":
        WorkflowPrBindingRepository(SPEC).retire(key)
    elif fault == "missing-source":
        CandidateStore.default_path().rename(CandidateStore.default_path().with_suffix(".offline"))
    elif fault in {"ready", "authorized", "possible", "approval-race"}:
        ticket = CandidateStore().observe(native.candidate)
        assert CandidateStore().record(ticket, "ready", "Passed")
        if fault == "approval-race":
            native.before_read = lambda: WorkStateStore().authorize(key, ticket, {6302: "1" * 64})
        elif fault != "ready":
            work.authorize(key, ticket, {6302: "1" * 64})
            if fault == "possible":
                work.claim_spec_merge(key, ticket, SpecificationMergeAttempt(SPEC, 90, HEAD, 1, "lost"))
    elif fault in {"running", "unknown-send"}:
        operations = native.operations
        operations.get_or_create(native.identity, expected_head_sha=HEAD, merge_method="squash", approval_credential_role="", reviewer_identity="", needs_approval=False)
        reserved = operations.reserve_attempt(native.identity, EffectName.MERGE, attempt_scope="specification:" + key)
        if fault == "unknown-send":
            assert operations.record_delivery_unknown(native.identity, EffectName.MERGE, reserved.attempt_id, reserved.operation.generation)
    elif fault == "collision":
        work.cancel(PRODUCT, 5000, "cancel-6302", "Other decision")
    prior = work.work(PRODUCT, 6302)
    result = invoke(*CANCEL, *args)
    assert result.exit_code == 1, result.output
    if fault in {"merged", "ready", "authorized", "possible", "approval-race"}:
        assert "reconciliation pending" in result.output, result.output
    if fault in {"running", "unknown-send"}:
        assert "lack definitive non-delivery evidence" in result.output
    assert WorkStateStore().work(PRODUCT, 6302) == prior
    assert work.specification(key).state in {"registered", "authorized"}
    assert work.initial_withdrawal("cancel-6302") is None
    assert not native.product.writes
    if fault == "possible":
        assert work.possible_spec_merge(key).attempt_id == "lost"


def test_retirement_interruption_replays_without_reopening_or_rechecking_native_head(published, monkeypatch):
    native = published
    key = native.binding.binding_id
    original = WorkflowPrBindingRepository._write_member_claims

    def interrupt(self, claims):
        raise OSError("Interrupted role release")

    monkeypatch.setattr(WorkflowPrBindingRepository, "_write_member_claims", interrupt)
    failed = invoke(*CANCEL, *WITHDRAW)
    assert failed.exit_code == 1 and "role retirement pending" in failed.output
    first = WorkStateStore().work(PRODUCT, 6302)
    assert first.terminal.kind == "cancelled" and not first.hold
    assert WorkStateStore().specification(key).state == "withdrawn"
    assert not native.product.writes
    blocked = invoke("register-successor", "--repo", PRODUCT, "--prior", "6302", "--issue", "6400", "--request-id", "premature")
    assert blocked.exit_code == 1 and "role retirement pending" in blocked.output
    assert not WorkStateStore().successor_request("premature")
    monkeypatch.setattr(WorkflowPrBindingRepository, "_write_member_claims", original)
    assert json.loads(invoke(*CANCEL, *WITHDRAW).stdout)["workflow_settled"]
    assert native.pr_reads == [(SPEC, 90)]
    assert WorkStateStore().work(PRODUCT, 6302) == first
    assert WorkflowPrBindingRepository(SPEC)._read_member_claims()["claims"] == {}


def test_racing_freeze_without_a_generation_change_prevents_withdrawal(published):
    native = published
    key = native.binding.binding_id
    ticket = CandidateStore().observe(native.candidate)
    native.before_read = lambda: WorkStateStore().authorize(key, ticket, {6302: "1" * 64})
    result = invoke(*CANCEL, *WITHDRAW)
    assert result.exit_code == 1 and "exact registered initial specification" in result.output
    state = WorkStateStore().work(PRODUCT, 6302)
    assert state.generation == 2 and state.hold == key and not state.terminal
    assert WorkStateStore().specification(key).ticket == ticket


@pytest.mark.asyncio
async def test_confirmed_planning_send_is_reconciled_through_management_without_resending(tmp_path, monkeypatch):
    import httpx

    from tests.test_managed_specification_workflow import PRODUCT as product
    from tests.test_managed_specification_workflow import FamilyScenario

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    await env.engine._reconcile_registered_planning_prs(product)
    (seen,) = env.engine.current_planning_pr_observations(product, "specification")
    read = env.planning.get_pull_request_metadata_strict

    def unavailable(*args):
        raise OSError("Native readback interrupted")

    def send(request):
        response = env.merge(request)
        monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", unavailable)
        return response

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: client)
        await env.engine._advance_registered_specification_merges(product)
    monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", read)
    work = WorkStateStore()
    assert work.possible_spec_merge(seen.binding_id).head_sha == seen.head_sha
    assert work.work(product, 7).adopted is None
    args = ["cancel-work", "--repo", product, "--issue", "7", "--request-id", "cancel-7", "--reason", "Owner cancelled", "--withdraw-spec-pr", "61", "--expected-head", seen.head_sha, "--owner-evidence", "approval-7"]
    result = invoke(*args)
    assert result.exit_code == 1 and "reconciliation adopted" in result.output, result.output
    assert WorkStateStore().work(product, 7).adopted.commit == env.planning.pulls[61]["merge_commit_sha"]
    assert work.possible_spec_merge(seen.binding_id) is None
    assert invoke(*args).exit_code == 1
    assert not work.work(product, 7).terminal and not work.initial_withdrawal("cancel-7")
    assert env.sends == [seen.head_sha]


def test_an_adopted_issue_with_an_amendment_cannot_use_initial_withdrawal(tmp_path, monkeypatch):
    from tests.test_managed_specification_workflow import PRODUCT as product
    from tests.test_managed_specification_workflow import FamilyScenario, adopt_standalone, git

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    adopt_standalone(env)
    work = WorkStateStore()
    state = work.work(product, 7)
    baseline = state.adopted.commit
    document = git(env.s, "show", baseline + ":changes/7.md").replace("value 7", "value 70").replace("equals 7", "equals 70") + "\n"
    amendment = env.workflow.amend(product, 7, "amend", baseline, state.generation, "owner approval", document)
    pending = work.work(product, 7)
    binding = work.specification(amendment.binding_id).binding
    head = git(env.s, "rev-parse", binding.head_ref)
    result = invoke("cancel-work", "--repo", product, "--issue", "7", "--request-id", "stop", "--reason", "Owner cancelled", "--withdraw-spec-pr", str(binding.pr_number), "--expected-head", head, "--owner-evidence", "decision")
    assert result.exit_code == 1 and "held unadopted work" in result.output
    assert work.work(product, 7) == pending and pending.hold == binding.binding_id
    assert work.history(product, 7) == (state.adopted,)
    assert work.specification(binding.binding_id).state == "registered"
    assert env.planning.creations == 2 and len(env.sends) == 1


@pytest.mark.asyncio
async def test_tracking_successor_children_require_their_own_published_review_and_integration(tmp_path, monkeypatch):
    from tests.test_managed_specification_workflow import PAIR as pair
    from tests.test_managed_specification_workflow import FamilyScenario

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    repo, spec = pair.implementation.canonical_name, pair.specification.canonical_name
    assert env.submit()["groups"][0]["specification_pr"] == 61
    original = env.planning.get_pull_request_metadata_strict(spec, 61)["head"]["sha"]
    cancel = invoke("cancel-work", "--repo", repo, "--issue", "7", "--request-id", "cancel-7", "--reason", "Owner chose family", "--withdraw-spec-pr", "61", "--expected-head", original, "--owner-evidence", "approval-7")
    assert cancel.exit_code == 0, cancel.output
    family = FamilyNative(pair, 12, (19, 23))
    for field in ("issues", "children", "parents", "dependencies"):
        getattr(env.github, field).update(getattr(family, field))
    link = invoke("register-successor", "--repo", repo, "--prior", "7", "--issue", "12", "--request-id", "successor-12")
    assert link.exit_code == 0, link.output
    assert env.planning.creations == 1 and not env.sends
    submission = invoke("submit-work", "--repo", repo, "--issue", "12", "--request-id", "submit-12")
    assert submission.exit_code == 0, submission.output
    assert json.loads(submission.stdout)["groups"][0]["specification_pr"] == 62
    work = WorkStateStore()
    before = work.work(repo, 7)
    assert before.terminal.kind == "cancelled" and not before.adopted
    assert not work.work(repo, 12).hold and not work.work(repo, 12).adopted
    children = [work.work(repo, n) for n in (19, 23)]
    assert children[0].hold == children[1].hold and children[0].hold
    assert not any(child.adopted for child in children)
    head = env.planning.get_pull_request_metadata_strict(spec, 62)["head"]["sha"]
    denied = invoke("cancel-work", "--repo", repo, "--issue", "19", "--request-id", "wrong-group", "--reason", "No group authority", "--withdraw-spec-pr", "62", "--expected-head", head, "--owner-evidence", "decision")
    assert denied.exit_code == 1 and "standalone" in denied.output
    assert [work.work(repo, n) for n in (19, 23)] == children
    await env.engine._reconcile_registered_planning_prs(repo)
    await env.engine._advance_registered_specification_merges(repo)
    assert env.sends == [head] and head != original
    assert [p["operation"] for p in env.prompts] == ["draft", "draft", "review"]
    assert [work.work(repo, n).adopted.path for n in (19, 23)] == ["changes/19.md", "changes/23.md"]
    assert work.work(repo, 7) == before and not work.history(repo, 12)
    assert env.planning.pulls[61]["state"] == "open"
