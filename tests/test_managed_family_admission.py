"""Exercise the child fork/join, late controller gates and tracking-parent reconciliation."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.managed_family import ManagedFamilyAuthority, ManagedFamilyStore
from auto_coder.managed_family_admission import complete_managed_family, family_gates, managed_family_gate
from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
from auto_coder.specification_candidate_state import CandidateIdentity, CandidateTicket
from auto_coder.specification_cleanup_state import CleanupStore
from auto_coder.specification_repository import specification_pair_identity
from auto_coder.specification_work_state import FinalTarget, WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_managed_family import FamilyNative
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git, make_repo

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class Scenario:
    def __init__(self, root, monkeypatch):
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(root / "routing.sqlite"))
        self.github = FamilyNative(PAIR, 10, (11, 12, 13), {13: (11, 12)})
        self.events = []
        self.sends = []
        self.github.get_issue_timeline_strict = lambda _repo, _n: list(self.events)
        self.api = self.github.api_for

        def close(owner, name, n, **kw):
            self.sends.append(n)
            assert f"{owner}/{name}" == PRODUCT and (n, kw) == (10, {"state": "closed", "state_reason": "completed"})
            self.github.issues[n].update(kw)
            self.events.append({"event": "closed", "id": len(self.events) + 1})

        self.close = close
        self.github.api_for = self.api_for
        self.work = WorkStateStore()
        self.families = ManagedFamilyStore(self.work)
        self.authority = ManagedFamilyAuthority(self.github, store=self.families)
        self.plan = self.authority.submit(PRODUCT, 10, "submit", pair=PAIR, groups=((11, 12), (13,)), capture_submission=True)
        self.ledger = WorkflowPrBindingRepository(SPEC, root / "planning.json", root / "claims.json")
        self.pr = 60
        self.s = root / "spec"
        self.s_base = make_repo(self.s, SPEC, "planned")
        self.p_commit = make_repo(root / "product", PRODUCT, "main")

    def api_for(self, repo, **kw):
        if kw.get("required_permissions") == {"issues": "write"}:
            return SimpleNamespace(issues=SimpleNamespace(update=self.close))
        return self.api(repo, **kw)

    def adopt(self, members, attempt=None, while_pending=None):
        attempt = attempt or self.plan.group_attempt(members)
        self.pr += 1
        head = "spec-" + str(self.pr)
        group = {"family_issue": 10, "member_family_issues": tuple((n, 10) for n in members)} if len(members) > 1 else {}
        old = self.ledger.reserve(target_branch="planned", head_repository=SPEC, head_ref=head, purpose=WorkflowPrPurpose.SPECIFICATION, members=members, publication_attempt=attempt, implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="planned", **group)
        binding = self.ledger.confirm(old.binding.binding_id, self.pr, repository=SPEC, target_branch="planned", head_repository=SPEC, head_ref=head).binding
        self.work.register(binding, PAIR, {n: self.work.work(PRODUCT, n).generation for n in members})
        if while_pending:
            while_pending()
        git(self.s, "read-tree", self.s_base)
        for n in members:
            blob = git(self.s, "hash-object", "-w", "--stdin", data=self.github.issues[n]["body"] + f"\n## Requirements\nREQ-001: Deliver outcome {n}.\n")
            git(self.s, "update-index", "--add", "--cacheinfo", f"100644,{blob},changes/{n}.md")
        commit = git(self.s, "commit-tree", git(self.s, "write-tree"), "-p", self.s_base, data=f"Adopt {attempt}")
        inputs = CandidateIdentity(binding.binding_id, specification_pair_identity(PAIR), SPEC, self.pr, commit, self.s_base, "review", "receipt", tuple((n, self.plan.member(n).objective, self.plan.member(n).source_identity) for n in members), "digest", "family-digest")
        ticket = CandidateTicket(inputs, 1)
        self.work.authorize(binding.binding_id, ticket, {n: "a" * 64 for n in members})
        self.work.adopt(binding.binding_id, ticket, commit)
        git(self.s, "update-ref", "refs/heads/planned", commit, self.s_base)
        self.s_base = commit
        return binding

    def deliver(self, number, kind="no_change"):
        ad = self.work.work(PRODUCT, number).adopted
        target = FinalTarget(kind, PRODUCT, "main", self.p_commit, number + 100 if kind == "pr" else None, f"bound-{number}" if kind == "pr" else "", f"verified-{number}")
        row = self.work.reserve_final(PRODUCT, number, ad.adoption_id, target, f"final-{number}")
        if kind == "pr":
            self.work.mark_possible(row.request_id, row.token, effect_identity=f"native-{number}")
        self.work.complete_final(row.request_id, row.token, self.p_commit)

    def settle(self, number):
        cleanup = CleanupStore(self.work)
        row = cleanup.prepare(PRODUCT, number)
        cleanup.already_clean(row, self.s_base)

    def gate(self, n):
        return managed_family_gate(self.github, PRODUCT, n)


def test_fork_join_requires_own_adoption_and_current_prerequisite_closure(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    unrelated = FamilyNative(PAIR, 88)
    s.github.issues.update(unrelated.issues)
    s.github.children.update(unrelated.children)
    s.github.parents.update(unrelated.parents)
    assert s.gate(10).status == "tracking" and s.gate(11).status == "waiting" and s.gate(88) is None
    s.adopt((13,))
    s.github.issues[11].update(state="closed", state_reason="completed")
    s.github.issues[12].update(state="closed", state_reason="not_planned")
    assert s.gate(13).eligible
    assert not complete_managed_family(s.github, PRODUCT, 10)[0] and not s.sends
    s.adopt((11, 12))
    assert not s.gate(11).eligible and not s.gate(12).eligible
    s.github.issues[11]["state"] = s.github.issues[12]["state"] = "open"
    gates = family_gates(s.github, s.plan)
    assert gates[11].eligible and gates[12].eligible and not gates[13].eligible
    s.deliver(11, "pr")
    assert not s.gate(13).eligible
    s.deliver(12)
    assert s.gate(13).status == "waiting"
    s.github.issues[11]["state"] = s.github.issues[12]["state"] = "closed"
    assert s.gate(13).eligible and not CleanupStore(s.work).by_work(PRODUCT, 11)
    s.github.offline.add(11)
    assert s.gate(13).status == "deferred"
    s.github.offline.clear()
    s.github.dependencies[13] = ()
    assert not s.gate(13).eligible


def test_new_specification_amendment_authorizes_only_current_contract(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    first = s.adopt((13,))
    s.adopt((11, 12))
    s.github.issues[11]["state"] = s.github.issues[12]["state"] = "closed"
    original = s.gate(13)
    assert original.eligible
    from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
    from auto_coder.specification_artifact import SpecificationArtifactReference, read_specification_artifact

    identity = IssueAttemptIdentity(*PRODUCT.split("/"), 13, "ongoing")
    guard = IssueDispatchGuard()
    claim = guard.reserve(identity, CandidateHandoff("local-codex", "local"))
    contracts = ManagedImplementationContracts(s.github, work=s.work, dispatch_guard=guard, artifact_reader=lambda a: read_specification_artifact(s.s, SPEC, SpecificationArtifactReference(PRODUCT, SPEC, 13, a.commit, a.path)))

    def resolve():
        return contracts.resolve_attempt(PRODUCT, 13, identity.implementation_attempt_id, incarnation=claim.claim_incarnation)

    baseline = resolve()

    def continue_baseline():
        assert s.work.work(PRODUCT, 13).hold
        assert s.gate(13) == original and resolve() == baseline

    s.ledger.retire(first.binding_id)
    s.adopt((13,), "amend", while_pending=continue_baseline)
    current = s.gate(13)
    assert current.eligible and current.generation != original.generation and current.adoption_id != first.binding_id
    contracts = ManagedImplementationContracts(s.github, work=s.work)
    with pytest.raises(ManagedContractUnavailable, match="family"):
        contracts.resolve_attempt(PRODUCT, 13, "old", incarnation="old", expected_adoption_id=first.binding_id)


def test_strict_gate_on_recovery_and_normal_worker_uses_real_slot_and_suppresses_replay(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    config = AutomationConfig(repo_name=PRODUCT)
    engine = AutomationEngine(s.github, config)
    engine.implementation_slots = ImplementationSlotRepository(PRODUCT, 3, tmp_path / "slots.json")
    monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda _: True)
    monkeypatch.setattr(engine, "_cached_issue_refusal", lambda *_: pytest.fail("Legacy body refusal evaluated for submitted family"))
    calls = []

    def dispatch(_repo, candidate, *args, **kwargs):
        calls.append(candidate.data["number"])
        return CandidateProcessingResult(type="issue", number=candidate.data["number"], success=True)

    monkeypatch.setattr(engine, "_process_single_candidate_reserved", dispatch)

    def run(n):
        return engine._process_single_candidate_unified(PRODUCT, Candidate("issue", dict(s.github.issues[n]), 0), config, origin="worker")

    for n in (10, 11, 13):
        assert not run(n).success
    assert not calls
    assert engine._authorize_issue_dispatch(PRODUCT, 13, s.github.issues[13]) is None
    s.adopt((11, 12))
    s.adopt((13,))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, (11, 12)))
    assert sorted(calls) == [11, 12], results
    for n in (11, 12):
        run(n)
    assert sorted(calls) == [11, 12]
    assert engine._authorize_issue_dispatch(PRODUCT, 11, s.github.issues[11])["id"] == 10011
    with pytest.raises(ManagedContractUnavailable, match="No active controller ownership"):
        ManagedImplementationContracts(s.github).resolve_attempt(PRODUCT, 13, "force", incarnation="stale")
    s.github.issues[11]["state"] = s.github.issues[12]["state"] = "closed"
    run(13)
    assert sorted(calls) == [11, 12, 13]


def completed_children(s):
    s.adopt((11, 12))
    s.adopt((13,))
    for n in (11, 12, 13):
        s.deliver(n, "pr" if n == 11 else "no_change")
        if n != 13:
            s.settle(n)
    assert not complete_managed_family(s.github, PRODUCT, 10)[0] and not s.sends
    s.settle(13)


def test_parent_needs_every_cleanup_and_preserves_reopen_across_restart(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    completed_children(s)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: complete_managed_family(s.github, PRODUCT, 10), (1, 2)))
    assert all(success for success, _ in results) and s.sends == [10], results
    s.github.issues[10].update(state="open", state_reason=None)
    s.events.append({"event": "reopened", "id": 2})
    assert not complete_managed_family(s.github, PRODUCT, 10)[0] and s.sends == [10]


@pytest.mark.parametrize("fault", ["reopened", "prepare", "unknown", "reject", "late_cleanup"])
def test_parent_close_attribution_and_preparation_recovery(tmp_path, monkeypatch, fault):
    from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubRequestError

    s = Scenario(tmp_path, monkeypatch)
    completed_children(s)
    real = s.close
    if fault == "reopened":
        s.events.extend([{"event": "closed", "id": 1}, {"event": "reopened", "id": 2}])
    elif fault in ("prepare", "late_cleanup"):

        def failed(repo, **kwargs):
            if kwargs.get("required_permissions") == {"issues": "write"}:
                if fault == "prepare":
                    raise OSError("Could not prepare sender")
                cleanups = CleanupStore(s.work)
                cleanups.discrepancy(cleanups.by_work(PRODUCT, 11), "Artifact reappeared")
            return s.api_for(repo, **kwargs)

        s.github.api_for = failed
    else:

        def uncertain(*args, **kwargs):
            s.sends.append(10)
            if fault == "reject":
                exc = GitHubRequestError.__new__(GitHubRequestError)
                exc.outcome = SimpleNamespace(delivery=DeliveryCertainty.DEFINITELY_NOT_SENT)
                exc.status_code = 403
                raise exc
            raise TimeoutError("Could not confirm the close")

        s.close = uncertain
    assert not complete_managed_family(s.github, PRODUCT, 10)[0]
    s.close, s.github.api_for = real, s.api_for
    ok, _ = complete_managed_family(s.github, PRODUCT, 10)
    if fault == "prepare":
        assert ok and s.sends == [10]
    elif fault == "reject":
        assert ok and s.sends == [10, 10]
    else:
        assert not ok and s.sends == ([10] if fault == "unknown" else [])


def test_retained_terminal_member_supplies_positive_receipt_across_family_revision(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    s.deliver(11)
    s.deliver(12, "pr")
    original = s.plan
    s.plan = s.authority.submit(PRODUCT, 10, "revision", pair=PAIR, expected_plan_id=original.plan_id, groups=((11,), (12,), (13,)))
    assert original != s.plan and not s.gate(13).eligible
    s.adopt((13,))
    s.github.issues[11]["state"] = s.github.issues[12]["state"] = "closed"
    assert s.gate(13).eligible
    s.deliver(13)
    for n in (11, 12, 13):
        s.settle(n)
    assert complete_managed_family(s.github, PRODUCT, 10)[0]


def test_closed_cancelled_prerequisite_allows_start_but_cannot_settle_parent(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    s.adopt((13,))
    s.deliver(11)
    s.work.cancel(PRODUCT, 12, "cancel", "Withdraw child", pair=PAIR, native_id=s.plan.member(12).native_id)
    s.github.issues[12].update(state="closed", state_reason="completed")
    s.github.issues[11]["state"] = "closed"
    assert s.gate(13).eligible
    s.github.issues[10].update(state="closed", state_reason="completed")
    assert not complete_managed_family(s.github, PRODUCT, 10)[0] and not s.sends


@pytest.mark.parametrize("fault", ["pre_wire_crash", "cleanup_changed", "success_lost"])
def test_parent_reserves_only_at_http_send_and_reconciles_after_restart(tmp_path, monkeypatch, fault):
    import httpx

    from auto_coder.util.gh_cache import GitHubClient
    from auto_coder.util.github_request_outcome import DiagnosticTransport

    s = Scenario(tmp_path, monkeypatch)
    completed_children(s)

    class NativeClient(FamilyNative, GitHubClient):
        pass

    s.github.__class__ = NativeClient

    def wire(request):
        real_close(*PRODUCT.split("/"), 10, state="closed", state_reason="completed")
        if fault == "success_lost":
            raise httpx.ReadTimeout("Response lost")
        return httpx.Response(200, json=s.github.issues[10], request=request)

    def admission(_):
        if fault == "pre_wire_crash":
            raise KeyboardInterrupt
        if fault == "cleanup_changed":
            cleanups = CleanupStore(s.work)
            cleanups.discrepancy(cleanups.by_work(PRODUCT, 12), "Adopted path reappeared")
        return True

    real_close = s.close
    with httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(wire), admission_hook=admission)) as client:
        s.close = lambda *_args, **kw: client.patch(f"https://api.github.com/repos/{PRODUCT}/issues/10", json=kw)
        if fault == "pre_wire_crash":
            with pytest.raises(KeyboardInterrupt):
                complete_managed_family(s.github, PRODUCT, 10)
            assert not s.sends
            fault = ""
        else:
            assert not complete_managed_family(s.github, PRODUCT, 10)[0]
        done, reason = complete_managed_family(s.github, PRODUCT, 10)
    assert done == (fault != "cleanup_changed"), reason
    assert s.sends == ([] if fault == "cleanup_changed" else [10])


def test_superseded_lane_claim_cannot_dispatch_the_new_adoption(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    first = s.adopt((11, 12))
    s.adopt((13,))
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=PRODUCT))
    engine.config.ISSUE_ALLOWLIST = [7001]
    slots = ImplementationSlotRepository(PRODUCT, 1, tmp_path / "slots.json")
    engine.implementation_slots = slots
    engine._refresh_issue_stage_routing(PRODUCT, 11)
    original = s.gate(11)
    handoffs = []
    dispatch = engine._process_single_candidate

    def replace_before_admission(repo, candidate, origin):
        # The worker has passed its final lane refresh. A distinct writer adopts an amendment now.
        s.ledger.retire(first.binding_id)
        s.adopt((11, 12), "amend")
        return dispatch(repo, candidate, origin=origin)

    def accept(repo, candidate, *_args):
        handoffs.append(s.gate(candidate.data["number"]).adoption_id)
        return CandidateProcessingResult(type="issue", number=candidate.data["number"], success=True)

    monkeypatch.setattr(engine, "_process_single_candidate_reserved", accept)
    with monkeypatch.context() as patch:
        patch.setattr(engine, "_process_single_candidate", replace_before_admission)
        [stale] = engine.pump_issue_implementation_lane(PRODUCT, max_items=1, managed_members={11})

    current = s.gate(11)
    assert original.eligible and current.eligible and current.generation != original.generation
    assert (stale.target_number, stale.generation, stale.status) == (11, original.generation, "stale")
    assert not handoffs and slots.active_owners() == ()
    engine._refresh_issue_stage_routing(PRODUCT, 11)
    [fresh] = engine.pump_issue_implementation_lane(PRODUCT, max_items=1, managed_members={11})
    assert (fresh.target_number, fresh.generation, fresh.status) == (11, current.generation, "owned")
    assert handoffs == [current.adoption_id]


@pytest.mark.parametrize("fault, status", [("missing", "deferred"), ("unknown", "deferred"), ("unqualified", "deferred"), ("pr", "blocked"), ("id", "blocked"), ("number", "blocked"), ("repository", "blocked")])
def test_registered_dispatch_rejects_untrusted_closed_prerequisite(tmp_path, monkeypatch, fault, status):
    from auto_coder.managed_family_admission import registered_issue_gate

    s = Scenario(tmp_path, monkeypatch)
    s.adopt((13,))
    for n in (11, 12):
        s.github.issues[n].update(state="closed", state_reason="not_planned")

    def gate():
        return registered_issue_gate(s.github, PRODUCT, 13, check_open=True, check_dependencies=True)

    assert gate().eligible
    row = s.github.issues[11]
    if fault == "missing":
        s.github.offline.add(11)
    elif fault == "unknown":
        del row["state"]
    elif fault == "unqualified":
        del row["url"]
    elif fault == "pr":
        row["pull_request"] = {}
    elif fault == "id":
        row["id"] += 100
    elif fault == "number":
        s.github.issues[11] = dict(s.github.issues[12])
    else:
        row["repository_url"] = "https://api.github.com/repos/other/project"
    assert gate().status == status
    assert all(s.work.work(PRODUCT, n).terminal is None for n in (11, 12, 13))
