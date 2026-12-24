"""Bounded routing observations at the real engine and strict adapter boundaries."""

import asyncio
from collections import Counter

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.managed_family import FamilyBlocked, ManagedFamilyAuthority, ManagedFamilyStore
from tests.test_managed_family import FamilyNative
from tests.test_specification_work_state import PAIR, PRODUCT

CHILDREN = (11, 12, 13, 14, 15)
WAIT = "The submitted group needs a complete current adoption and available product work"


class CountedNative(FamilyNative):
    def __init__(self):
        super().__init__(PAIR, 10, CHILDREN, {12: (11,), 13: (11,), 14: (11, 13), 15: (11, 13)})
        self.calls = Counter()

    def get_issue_dispatch_snapshot_strict(self, repo, n, *, fresh=False):
        self.calls["issue"] += 1
        return super().get_issue_dispatch_snapshot_strict(repo, n, fresh=fresh)

    def get_parent_issue_details_strict(self, repo, n, *, fresh=False):
        self.calls["parent"] += 1
        return super().get_parent_issue_details_strict(repo, n, fresh=fresh)

    def get_direct_sub_issues_strict(self, repo, n, *, fresh=False):
        self.calls["children"] += 1
        return super().get_direct_sub_issues_strict(repo, n, fresh=fresh)

    def get_blocked_by_strict(self, repo, n, *, fresh=False):
        self.calls["dependencies"] += 1
        return super().get_blocked_by_strict(repo, n, fresh=fresh)

    def api_for(self, repo, **options):
        assert options.get("required_permissions", {}) in ({}, {"contents": "read"})
        return super().api_for(repo, **options)


@pytest.fixture
def family(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(tmp_path / "routing.sqlite"))
    native = CountedNative()
    plan = ManagedFamilyAuthority(native).submit(PRODUCT, 10, "registered", pair=PAIR, groups=tuple((n,) for n in CHILDREN), capture_submission=True)
    engine = AutomationEngine(native, AutomationConfig(repo_name=PRODUCT))
    monkeypatch.setattr(engine, "_process_single_candidate", lambda *a, **k: pytest.fail("Provider dispatch while waiting"))
    native.calls.clear()
    return engine, native, plan


def assert_waiting(engine, outcomes):
    assert [(o.status, o.reason, o.retryable, o.eligible) for o in outcomes] == [("waiting", WAIT, False, False)] * len(outcomes)
    assert engine.issue_stage_routing.pending(PRODUCT, "implementation") == ()
    assert engine.issue_stage_routing.pending(PRODUCT, "review") == ()


def test_five_independent_registered_decisions(family):
    engine, native, plan = family
    outcomes = [engine._route_registered_issue(PRODUCT, n) for n in CHILDREN]
    assert_waiting(engine, outcomes)
    assert {o.plan_id for o in outcomes} == {plan.plan_id}
    print("five independent decisions:", dict(native.calls))
    assert native.calls == Counter()


@pytest.mark.asyncio
async def test_ordinary_reconciliation_projects_all_waiting_members_once(family, monkeypatch):
    async def inline(call, *args, **kwargs):
        return call(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    engine, native, plan = family
    assert await engine._reconcile_managed_families(PRODUCT) == set(CHILDREN)
    assert native.calls == Counter()
    assert await engine._reconcile_managed_families(PRODUCT) == set(CHILDREN)
    assert native.calls == Counter()
    assert_waiting(engine, [engine.observe_managed_issue(PRODUCT, n) for n in CHILDREN])
    assert ManagedFamilyStore().by_root(PRODUCT, 10) == plan


def signal(engine, number, delivery):
    assert engine.invalidations.invalidate(EntityIdentity(PRODUCT, "issue", number), delivery, "issues", "edited")


@pytest.mark.parametrize("fault", ["edge", "incomplete", "offline", "membership"])
def test_unrelated_delivery_does_not_reconstruct_family_or_consume_event(family, monkeypatch, fault):
    engine, native, _ = family
    if fault == "edge":
        native.dependencies[12] = ()
    elif fault == "incomplete":
        monkeypatch.setattr(native, "get_blocked_by_strict", lambda *a, **k: None)
    elif fault == "offline":
        native.offline.add(12)
    else:
        native.children[10] = (11, 12, 13, 14)
    signal(engine, 12, "changed-12")
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 15)])
    assert native.calls == Counter()
    claim = engine.invalidations.claim(PRODUCT)
    assert claim and claim.identity == EntityIdentity(PRODUCT, "issue", 12)


def test_changed_generation_and_repository_cannot_borrow_observation(family):
    from dataclasses import replace

    from auto_coder.managed_family_admission import family_gates
    from auto_coder.managed_specification_workflow import route_managed_family

    engine, native, old = family
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 11)])
    current = ManagedFamilyAuthority(native).submit(PRODUCT, 10, "replacement", pair=PAIR, expected_plan_id=old.plan_id, groups=old.groups, capture_submission=True)
    assert current.plan_id != old.plan_id
    native.calls.clear()
    assert {gate.status for gate in family_gates(native, old).values()} == {"blocked"}
    outcome = engine._route_registered_issue(PRODUCT, 12)
    assert_waiting(engine, [outcome])
    assert outcome.plan_id == current.plan_id
    assert native.calls == Counter()
    foreign = replace(current, pair=replace(current.pair, implementation=replace(current.pair.implementation, repository_id=999)))
    assert {gate.status for gate in family_gates(native, foreign).values()} == {"blocked"}
    with pytest.raises(FamilyBlocked, match="implementation lane"):
        route_managed_family(engine, current, "elsewhere/project")


@pytest.mark.usefixtures("_use_real_commands")
def test_later_adoption_closure_and_fresh_worker_fence(tmp_path, monkeypatch):
    from auto_coder.automation_config import Candidate, CandidateProcessingResult
    from auto_coder.implementation_slots import ImplementationSlotRepository
    from tests.test_managed_family_admission import Scenario
    from tests.test_specification_candidate_publication import PRODUCT as product

    s = Scenario(tmp_path, monkeypatch)
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    engine.implementation_slots = ImplementationSlotRepository(product, 3, tmp_path / "slots.json")
    monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda _: True)
    dispatched = []

    def dispatch(repo, candidate, *args, **kwargs):
        assert repo == product
        dispatched.append(candidate.data["number"])
        return CandidateProcessingResult(type="issue", number=candidate.data["number"], success=True)

    monkeypatch.setattr(engine, "_process_single_candidate_reserved", dispatch)
    assert engine._route_registered_issue(product, 13).status == "waiting"
    s.adopt((11, 12))
    s.adopt((13,))
    s.github.issues[11]["state"] = "closed"
    assert engine._route_registered_issue(product, 13).reason == "Awaiting closure of #12"
    s.github.issues[12]["state"] = "closed"
    ready = engine._route_registered_issue(product, 13)
    assert ready.eligible

    def run():
        return engine._process_single_candidate_unified(product, Candidate("issue", dict(s.github.issues[13]), 0), engine.config, origin="worker")

    # No webhook/fence change: final authorization must independently reread.
    s.github.issues[12]["state"] = "open"
    assert not run().success and dispatched == []
    s.github.issues[12]["state"] = "closed"
    s.github.dependencies[13] = (11,)
    before = len(s.github.reads)
    assert not run().success
    assert len(s.github.reads) > before and dispatched == []
    s.github.dependencies[13] = (11, 12)
    assert run().success
    assert dispatched == [13]
    run()
    assert dispatched == [13]


def test_ordinary_lane_pass_coalesces_waiting_members(family):
    from auto_coder.issue_stage_routing import implementation_classification

    engine, native, _ = family
    for n in CHILDREN:
        engine.issue_stage_routing.reconcile(implementation_classification(PRODUCT, n, "stale-generation", 0, True, ()))
    outcomes = engine.pump_issue_implementation_lane(PRODUCT, max_items=5)
    assert [(o.target_number, o.generation, o.status) for o in outcomes] == [(n, "stale-generation", "stale") for n in CHILDREN]
    assert engine.issue_stage_routing.pending(PRODUCT, "implementation") == ()
    print("ordinary five-member lane pass:", dict(native.calls))
    # Only the five strict row refreshes remain.
    assert native.calls == Counter(issue=5)


def test_registered_routing_preserves_intake_trace_and_mounted_detail(family):
    from unittest.mock import patch

    from auto_coder.execution_trace import EventKind, Outcome, get_trace_collector
    from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail

    engine, native, plan = family
    collector = get_trace_collector()
    with patch("auto_coder.dashboard.ui") as ui:
        for n in CHILDREN:
            with collector.start_execution(PRODUCT, "issue", n, origin="worker"):
                assert_waiting(engine, [engine._route_registered_issue(PRODUCT, n)])
            events = collector.get_snapshot(repository=PRODUCT, item_type="issue", item_number=n).events
            (stage,) = [event for event in events if event.kind == EventKind.STAGE_RESULT and event.stage_id == "issue.specification-intake"]
            assert stage.outcome == Outcome.DEFERRED.value
            assert stage.facts == {"admission": "waiting", "reason": WAIT, "plan_id": plan.plan_id}
            _assert_required_stage_visible(_mounted_detail(ui, "issue", n, PRODUCT), "specification intake")
    assert native.calls == Counter()


def test_other_client_and_native_repository_identity_are_not_reused(family):
    from types import SimpleNamespace

    from auto_coder.managed_family_admission import family_gates

    engine, native, plan = family
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 11)])
    other = CountedNative()
    assert {gate.status for gate in family_gates(other, plan).values()} == {"waiting", "tracking"}
    assert other.calls == Counter(issue=12, parent=12, children=12, dependencies=12)
    wrong_repository = CountedNative()
    api = wrong_repository.api_for

    def different(repo, **kwargs):
        result = api(repo, **kwargs)
        result.repos = SimpleNamespace(get=lambda *args: {"full_name": repo, "id": 999})
        return result

    wrong_repository.api_for = different
    assert {gate.status for gate in family_gates(wrong_repository, plan).values()} == {"blocked"}
    assert wrong_repository.calls == Counter()


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("fault", ["prose", "offline", "cancelled", "missing", "closed", "identity"])
def test_registered_worker_uses_adopted_git_contract_and_only_target_native_reads(tmp_path, monkeypatch, fault):
    from auto_coder.automation_config import Candidate, CandidateProcessingResult
    from auto_coder.implementation_slots import ImplementationSlotRepository
    from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
    from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
    from auto_coder.specification_artifact import SpecificationArtifactReference, read_specification_artifact
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import SPEC, Scenario

    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    native = s.github
    engine = AutomationEngine(native, AutomationConfig(repo_name=product))
    engine.implementation_slots = ImplementationSlotRepository(product, 2, tmp_path / "slots.json")
    monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda _: True)
    identity = IssueAttemptIdentity(*product.split("/"), 11, "registered-attempt")
    guard = IssueDispatchGuard()
    claim = guard.reserve(identity, CandidateHandoff("local-codex", "local"))
    revision = s.work.work(product, 11).adopted
    contracts = ManagedImplementationContracts(native, work=s.work, dispatch_guard=guard, artifact_reader=lambda a: read_specification_artifact(s.s, SPEC, SpecificationArtifactReference(product, SPEC, 11, a.commit, a.path)))
    expected = contracts.current(product, 11)
    if fault == "prose":
        native.issues[11].update(title="Changed", body="## Objective\nRewritten\n## Requirements\nREQ-999: Obsolete.")
    elif fault == "offline":
        native.offline.update({10, 12, 13})
    elif fault == "cancelled":
        s.work.cancel(product, 11, "cancel", "Withdraw child", pair=s.plan.pair, native_id=s.plan.member(11).native_id)
    elif fault == "closed":
        native.issues[11]["state"] = "closed"
    elif fault == "identity":
        native.issues[11]["id"] += 1
    else:
        contracts.artifact_reader = lambda a: read_specification_artifact(s.s, SPEC, SpecificationArtifactReference(product, SPEC, 11, "0" * 40, a.path))
    native.reads.clear()
    relation_reads = Counter()
    for method in ("get_direct_sub_issues_strict", "get_parent_issue_details_strict", "get_blocked_by_strict"):

        def counted(repo, number, *, fresh=False, name=method, original=getattr(native, method)):
            relation_reads[name, number] += 1
            return original(repo, number, fresh=fresh)

        monkeypatch.setattr(native, method, counted)
    admission = engine.observe_managed_issue(product, 11)
    assert native.reads == []
    assert admission.eligible == (fault != "cancelled")
    if admission.eligible:
        assert admission.adoption_id == revision.adoption_id
    if fault == "missing":
        with pytest.raises(ManagedContractUnavailable, match="adopted specification"):
            contracts.resolve_attempt(product, 11, identity.implementation_attempt_id, incarnation=claim.claim_incarnation)
        assert native.reads == []
    else:
        resolved = []

        def dispatch(repo, candidate, *args, **kwargs):
            resolved.append(contracts.resolve_attempt(repo, 11, identity.implementation_attempt_id, incarnation=claim.claim_incarnation))
            return CandidateProcessingResult(type="issue", number=11, success=True)

        monkeypatch.setattr(engine, "_process_single_candidate_reserved", dispatch)
        result = engine._process_single_candidate_unified(product, Candidate("issue", dict(native.issues[11]), 0), engine.config, origin="worker")
        success = fault in {"prose", "offline"}
        assert result.success == success
        assert resolved == ([expected] if success else [])
        assert native.reads == [11] * (5 if success else 0 if fault == "cancelled" else 1)
    assert relation_reads == Counter()
    assert s.sends == []


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("fault", ["offline", "drift", "cancelled", "identity", "closed", "target-event", "sibling-event"])
def test_member_receipt_failure_preserves_independent_eligible_sibling(tmp_path, monkeypatch, fault):
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario

    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    assert engine._route_registered_issue(product, 12).eligible
    before = engine.issue_stage_routing.get(product, "implementation", 12)
    assert before is not None
    fetch = s.github.get_issue_dispatch_snapshot_strict

    def read(repo, number, *, fresh=False):
        if number == 11:
            if fault == "cancelled":
                s.work.cancel(product, 11, "cancel", "Withdraw child", pair=s.plan.pair, native_id=s.plan.member(11).native_id)
            elif fault.endswith("-event"):
                changed = 11 if fault == "target-event" else 12
                assert engine.invalidations.invalidate(EntityIdentity(product, "issue", changed), fault, "issues", "edited")
            elif fault == "offline":
                s.github.offline.add(11)
            elif fault == "drift":
                s.github.issues[11]["body"] = "## Objective\nDifferent text"
            elif fault == "identity":
                s.github.issues[11]["id"] += 1
            else:
                s.github.issues[11]["state"] = "closed"
        return fetch(repo, number, fresh=fresh)

    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", read)
    s.github.reads.clear()
    engine._route_registered_issue(product, 11)
    assert s.github.reads == [11]
    assert (engine.issue_stage_routing.get(product, "implementation", 11) is not None) == (fault in {"drift", "sibling-event"})
    assert engine.issue_stage_routing.get(product, "implementation", 12) == before
    if fault.endswith("-event"):
        claim = engine.invalidations.claim(product)
        assert claim and claim.identity == EntityIdentity(product, "issue", 11 if fault == "target-event" else 12)
    assert not s.sends


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("kind", ["admission", "throttle", "transport", "denied-first"])
def test_projection_request_failure_keeps_checked_sibling_and_original_error(tmp_path, monkeypatch, kind):
    from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubRequestError
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario
    from tests.test_pending_work_resumption import _admission_deferral, _github_error

    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    denied, eligible = (11, 12) if kind == "denied-first" else (12, 11)
    expected = s.gate(eligible)
    assert expected.eligible
    if kind == "denied-first":
        failure = _github_error(GitHubApiOutcome.FORBIDDEN)
    elif kind == "admission":
        failure = _admission_deferral()
    elif kind == "throttle":
        failure = _github_error(GitHubApiOutcome.PRIMARY_THROTTLED, retry_after=90)
    else:
        failure = _github_error(GitHubApiOutcome.TRANSPORT_FAILURE, delivery=DeliveryCertainty.INDETERMINATE)
    reads = Counter()
    fetch = s.github.get_issue_dispatch_snapshot_strict
    wakes = []
    monkeypatch.setattr(engine, "_wake_pending_work", lambda: wakes.append(1))
    monkeypatch.setattr(engine, "_process_single_candidate", lambda *a, **k: pytest.fail("No provider dispatch is allowed"))

    def native(repo, number, *, fresh=False):
        if not fresh:
            reads[number] += 1
            if number == denied and reads[number] == 1:
                raise failure
        return fetch(repo, number, fresh=fresh)

    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", native)
    from auto_coder.managed_specification_workflow import route_managed_family

    with pytest.raises(GitHubRequestError) as caught:
        route_managed_family(engine, s.plan, product)
    assert caught.value is failure
    (row,) = engine.issue_stage_routing.pending(product, "implementation")
    assert (row.target_number, row.generation) == (eligible, expected.generation)
    assert wakes == [1] and reads == Counter({11: 1, 12: 1})
    assert s.sends == []


@pytest.mark.asyncio
async def test_draining_prevents_new_producer_family_observations(family):
    engine, native, plan = family
    engine.request_graceful_shutdown("SIGTERM")
    assert await engine._reconcile_managed_families(PRODUCT) == set()
    assert native.calls == Counter()
    assert ManagedFamilyStore().active(PRODUCT) == (plan,)


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("failure", ["missing", "changed", "unreadable", "valid"])
def test_native_requests_are_limited_to_eligible_target_and_required_dependency(tmp_path, monkeypatch, failure):
    from contextlib import ExitStack

    import httpx

    from auto_coder.managed_family_admission import registered_issue_gate
    from auto_coder.util.gh_cache import GitHubClient
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario

    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    s.adopt((13,))
    s.github.issues[11]["state"] = "closed"
    native = GitHubClient(token="fixture-controller-issue-read")
    engine = AutomationEngine(native, AutomationConfig(repo_name=product))
    paths = []
    target = f"/repos/{product}/issues/13"
    dependencies = target + "/dependencies/blocked_by"
    prerequisites = [f"/repos/{product}/issues/{n}" for n in (11, 12)]

    def request(req):
        assert req.method == "GET"
        paths.append(req.url.path)
        if req.url.path in prerequisites:
            return httpx.Response(200, json=s.github.issues[int(req.url.path.split("/")[-1])])
        if req.url.path == target:
            return httpx.Response(200, json={**s.github.issues[13], "body": "## Requirements\nREQ-999: Ignore this stale body."})
        if req.url.path == target + "/parent":
            return httpx.Response(200, json=s.github._link(10))
        if req.url.path == target + "/sub_issues":
            return httpx.Response(200, json=[])
        if req.url.path == dependencies:
            if failure == "unreadable":
                return httpx.Response(403, json={"message": "Forbidden"})
            return httpx.Response(200, json=[s.github._link(11)] + ([] if failure == "changed" else [s.github._link(12)]))
        return httpx.Response(403, json={"message": "No access to an unrelated Issue"})

    with ExitStack() as stack:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda **kwargs: stack.enter_context(httpx.Client(transport=httpx.MockTransport(request))))
        assert engine._route_registered_issue(product, 13).status == "waiting"
        assert paths == prerequisites
        paths.clear()
        if failure != "missing":
            s.github.issues[12]["state"] = "closed"
        gate = registered_issue_gate(native, product, 13, check_open=True, check_dependencies=True)
        assert gate.status == {"missing": "waiting", "changed": "deferred", "unreadable": "deferred", "valid": "eligible"}[failure], gate.reason
        assert paths == prerequisites + ([] if failure == "missing" else [target, dependencies])
        if gate.eligible:
            from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository

            paths.clear()
            slots = ImplementationSlotRepository(product, 2, tmp_path / "slots.json")
            owner = ImplementationOwner("issue", 13)
            execution = slots.start_execution(owner, github_client=native, generation=gate.generation)
            assert execution is not None
            # Only the slot operation needs direct parent/child exclusion.
            # Even without HTTP caching it must never inspect sibling Issues.
            assert paths == [target, target + "/parent", target + "/sub_issues", target] * 3
            slots.finish_execution(owner, execution)
