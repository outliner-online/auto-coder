"""Bounded routing observations at the real engine and strict adapter boundaries."""

import asyncio
import sqlite3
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
    assert native.calls == Counter(issue=60, parent=60, children=60, dependencies=60)


def test_single_decision_keeps_two_stability_reads(family):
    engine, native, _ = family
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 12)])
    print("one decision:", dict(native.calls))
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)


@pytest.mark.asyncio
async def test_ordinary_reconciliation_projects_all_waiting_members_once(family, monkeypatch):
    async def inline(call, *args, **kwargs):
        return call(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    engine, native, plan = family
    assert await engine._reconcile_managed_families(PRODUCT) == set(CHILDREN)
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)
    # The production pass does not survive the next reconciliation.
    assert await engine._reconcile_managed_families(PRODUCT) == set(CHILDREN)
    assert native.calls == Counter(issue=24, parent=24, children=24, dependencies=24)
    assert_waiting(engine, [engine.observe_managed_issue(PRODUCT, n) for n in CHILDREN])
    assert ManagedFamilyStore().by_root(PRODUCT, 10) == plan


def test_burst_in_one_pass_and_nonrenewing_expiry(family):
    from auto_coder.managed_family_admission import FamilyRoutingPass

    engine, native, _ = family
    now = [100.0]
    routing_pass = FamilyRoutingPass(lambda r, n: engine.invalidations.issue_change_revision(EntityIdentity(r, "issue", n)), clock=lambda: now[0])
    outcomes = []
    for n in CHILDREN:
        outcomes.append(engine._route_registered_issue(PRODUCT, n, routing_pass=routing_pass))
        now[0] += 1
    assert_waiting(engine, outcomes)
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)
    now[0] = 105.0
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 12, routing_pass=routing_pass)])
    # Each later decision gets fresh evidence; the expired shared pass stays stale.
    assert native.calls == Counter(issue=24, parent=24, children=24, dependencies=24)
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 13, routing_pass=routing_pass)])
    assert native.calls == Counter(issue=36, parent=36, children=36, dependencies=36)


def signal(engine, number, delivery):
    assert engine.invalidations.invalidate(EntityIdentity(PRODUCT, "issue", number), delivery, "issues", "edited")


@pytest.mark.parametrize("fault", ["edge", "incomplete", "offline", "membership"])
def test_observed_invalidation_revokes_entire_family_and_recovers(family, monkeypatch, fault):
    engine, native, _ = family
    routing_pass = engine._family_routing_pass()
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 11, routing_pass=routing_pass)])
    original = native.get_blocked_by_strict
    if fault == "edge":
        native.dependencies[12] = ()
    elif fault == "incomplete":
        monkeypatch.setattr(native, "get_blocked_by_strict", lambda *a, **k: None)
    elif fault == "offline":
        native.offline.add(12)
    else:
        native.children[10] = (11, 12, 13, 14)
    signal(engine, 12, "changed-12")
    failed = engine._route_registered_issue(PRODUCT, 15, routing_pass=routing_pass)
    assert failed.status == ("blocked" if fault == "membership" else "deferred")
    assert not failed.eligible and failed.failure is not None
    assert engine.issue_stage_routing.pending(PRODUCT, "implementation") == ()
    native.dependencies[12] = (11,)
    native.offline.clear()
    native.children[10] = CHILDREN
    monkeypatch.setattr(native, "get_blocked_by_strict", original)
    native.calls.clear()
    # No fresh signal is needed to recover a failed read: failure was not cached.
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 15, routing_pass=routing_pass)])
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)


def test_changed_generation_and_repository_cannot_borrow_observation(family):
    from dataclasses import replace

    from auto_coder.managed_family_admission import family_gates
    from auto_coder.managed_specification_workflow import route_managed_family

    engine, native, old = family
    routing_pass = engine._family_routing_pass()
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 11, routing_pass=routing_pass)])
    current = ManagedFamilyAuthority(native).submit(PRODUCT, 10, "replacement", pair=PAIR, expected_plan_id=old.plan_id, groups=old.groups, capture_submission=True)
    assert current.plan_id != old.plan_id
    native.calls.clear()
    assert {gate.status for gate in family_gates(native, old, routing_pass=routing_pass).values()} == {"blocked"}
    outcome = engine._route_registered_issue(PRODUCT, 12, routing_pass=routing_pass)
    assert_waiting(engine, [outcome])
    assert outcome.plan_id == current.plan_id
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)
    foreign = replace(current, pair=replace(current.pair, implementation=replace(current.pair.implementation, repository_id=999)))
    assert {gate.status for gate in family_gates(native, foreign, routing_pass=routing_pass).values()} == {"blocked"}
    with pytest.raises(FamilyBlocked, match="implementation lane"):
        route_managed_family(engine, current, "elsewhere/project", routing_pass=routing_pass)
    native.issues[12]["url"] = "https://api.github.com/repos/elsewhere/project/issues/12"
    routing_pass.observe_issue(PRODUCT, 12, native.issues[12])
    assert engine._route_registered_issue(PRODUCT, 12, routing_pass=routing_pass).status == "blocked"


def test_strict_snapshot_and_unreadable_fence_revoke_reuse(family, monkeypatch):
    engine, native, _ = family
    routing_pass = engine._family_routing_pass()
    engine._route_registered_issue(PRODUCT, 11, routing_pass=routing_pass)
    native.issues[12]["body"] += "\nBlocked-By: #13\n"
    engine._route_issue_stages_authoritatively(PRODUCT, 12, native.issues[12], routing_pass=routing_pass)
    assert native.calls["issue"] > 12
    native.issues[12]["body"] = native.issues[12]["body"].removesuffix("\nBlocked-By: #13\n")

    def unavailable(*args):
        raise sqlite3.OperationalError("Native delivery journal unavailable")

    monkeypatch.setattr(engine.invalidations, "issue_change_revision", unavailable)
    native.calls.clear()
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 12, routing_pass=routing_pass)])
    assert native.calls == Counter(issue=24, parent=24, children=24, dependencies=24)


def test_two_read_instability_is_still_deferred(family, monkeypatch):
    engine, native, _ = family
    fetch = native.get_issue_dispatch_snapshot_strict
    changed = False

    def moving(repo, n, **kwargs):
        nonlocal changed
        raw = fetch(repo, n, **kwargs)
        if n == 10 and not changed:
            changed = True
            native.issues[10]["updated_at"] = "2026-11-03T09:01:00Z"
        return raw

    monkeypatch.setattr(native, "get_issue_dispatch_snapshot_strict", moving)
    result = engine._route_registered_issue(PRODUCT, 12)
    assert result.status == "deferred"
    assert result.reason == "The native family or a submitted revision changed during observation"
    assert result.retryable and not result.eligible
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)
    assert engine.issue_stage_routing.pending(PRODUCT, "implementation") == ()


@pytest.mark.usefixtures("_use_real_commands")
def test_later_adoption_delivery_and_fresh_worker_fence(tmp_path, monkeypatch):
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
    routing_pass = engine._family_routing_pass()
    assert engine._route_registered_issue(product, 13, routing_pass=routing_pass).status == "waiting"
    s.adopt((11, 12))
    s.adopt((13,))
    s.deliver(11)
    assert engine._route_registered_issue(product, 13, routing_pass=routing_pass).reason == "Awaiting verified product delivery of #12"
    s.deliver(12)
    ready = engine._route_registered_issue(product, 13, routing_pass=routing_pass)
    assert ready.eligible

    def run():
        return engine._process_single_candidate_unified(product, Candidate("issue", dict(s.github.issues[13]), 0), engine.config, origin="worker")

    # No webhook/fence change: final authorization must independently reread.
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
    # Five independent strict row refreshes, one complete stable family read.
    assert native.calls == Counter(issue=17, parent=12, children=12, dependencies=12)


def test_reused_observation_preserves_intake_trace_and_mounted_detail(family):
    from unittest.mock import patch

    from auto_coder.execution_trace import EventKind, Outcome, get_trace_collector
    from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail

    engine, native, plan = family
    collector = get_trace_collector()
    routing_pass = engine._family_routing_pass()
    with patch("auto_coder.dashboard.ui") as ui:
        for n in CHILDREN:
            with collector.start_execution(PRODUCT, "issue", n, origin="worker"):
                assert_waiting(engine, [engine._route_registered_issue(PRODUCT, n, routing_pass=routing_pass)])
            events = collector.get_snapshot(repository=PRODUCT, item_type="issue", item_number=n).events
            (stage,) = [event for event in events if event.kind == EventKind.STAGE_RESULT and event.stage_id == "issue.specification-intake"]
            assert stage.outcome == Outcome.DEFERRED.value
            assert stage.facts == {"admission": "waiting", "reason": WAIT, "plan_id": plan.plan_id}
            _assert_required_stage_visible(_mounted_detail(ui, "issue", n, PRODUCT), "specification intake")
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)


def test_initial_slow_verification_does_not_spend_the_reuse_interval(family, monkeypatch):
    from auto_coder.managed_family_admission import FamilyRoutingPass

    engine, native, _ = family
    now = [100.0]
    routing_pass = FamilyRoutingPass(lambda r, n: 0, clock=lambda: now[0])
    fetch = native.get_issue_dispatch_snapshot_strict

    def slow(repo, n, **kwargs):
        now[0] += 1.0
        return fetch(repo, n, **kwargs)

    monkeypatch.setattr(native, "get_issue_dispatch_snapshot_strict", slow)
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 12, routing_pass=routing_pass)])
    assert now[0] == 112.0
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)


def test_delivery_during_verification_defers_and_later_rechecks(family, monkeypatch):
    engine, native, _ = family
    fetch = native.get_issue_dispatch_snapshot_strict
    sent = False

    def racing(repo, n, **kwargs):
        nonlocal sent
        if not sent:
            sent = True
            signal(engine, 10, "root-arrived-during-read")
        return fetch(repo, n, **kwargs)

    monkeypatch.setattr(native, "get_issue_dispatch_snapshot_strict", racing)
    routing_pass = engine._family_routing_pass()
    outcome = engine._route_registered_issue(PRODUCT, 12, routing_pass=routing_pass)
    assert (outcome.status, outcome.reason, outcome.retryable) == ("deferred", "The family changed during routing observation", True)
    assert native.calls == Counter(issue=12, parent=12, children=12, dependencies=12)
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 12, routing_pass=routing_pass)])
    assert native.calls == Counter(issue=24, parent=24, children=24, dependencies=24)


def test_explicit_invalidation_without_delivery_id_forces_native_reads(family):
    engine, native, _ = family
    routing_pass = engine._family_routing_pass()
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 11, routing_pass=routing_pass)])
    native.dependencies[12] = ()
    result = engine.observe_managed_issue(PRODUCT, 15, fresh_invalidation=True, routing_pass=routing_pass)
    assert result.status == "deferred" and result.retryable and not result.eligible
    assert native.calls == Counter(issue=24, parent=24, children=24, dependencies=24)


def test_other_client_and_native_repository_identity_are_not_reused(family):
    from types import SimpleNamespace

    from auto_coder.managed_family_admission import family_gates

    engine, native, plan = family
    routing_pass = engine._family_routing_pass()
    assert_waiting(engine, [engine._route_registered_issue(PRODUCT, 11, routing_pass=routing_pass)])
    other = CountedNative()
    assert {gate.status for gate in family_gates(other, plan, routing_pass=routing_pass).values()} == {"waiting", "tracking"}
    assert other.calls == Counter(issue=12, parent=12, children=12, dependencies=12)
    wrong_repository = CountedNative()
    api = wrong_repository.api_for

    def different(repo, **kwargs):
        result = api(repo, **kwargs)
        result.repos = SimpleNamespace(get=lambda *args: {"full_name": repo, "id": 999})
        return result

    wrong_repository.api_for = different
    assert {gate.status for gate in family_gates(wrong_repository, plan, routing_pass=routing_pass).values()} == {"blocked"}
    assert wrong_repository.calls == Counter()


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("fault", ["member", "topology", "drift", "late_drift"])
def test_member_receipt_failure_preserves_independent_eligible_sibling(tmp_path, monkeypatch, fault):
    import socket

    from auto_coder.managed_family_admission import managed_family_gate
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario

    def no_network(*args, **kwargs):
        pytest.fail("External network is forbidden in the routing fixture")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    monkeypatch.setattr(engine, "_process_single_candidate", lambda *a, **k: pytest.fail("Routing cannot dispatch a provider"))
    api = s.github.api_for

    def read_only(repo, **options):
        assert options.get("required_permissions", {}) in ({}, {"contents": "read"})
        return api(repo, **options)

    monkeypatch.setattr(s.github, "api_for", read_only)
    assert s.work.work(product, 11).adopted is not None
    assert s.work.work(product, 12).adopted is not None
    engine._route_registered_issue(product, 10)
    before = engine.issue_stage_routing.get(product, "implementation", 12)
    assert before is not None
    eligible = managed_family_gate(s.github, product, 12)
    assert eligible.eligible and eligible.generation == before.generation
    calls = Counter()
    fetch = s.github.get_issue_dispatch_snapshot_strict

    def failing(repo, number, *, fresh=False):
        calls[(number, fresh)] += 1
        if number == 11 and fresh == (fault == "topology"):
            if fault == "late_drift":
                s.github.dependencies[13] = (11,)
            raise RuntimeError("Isolated native failure on child 11 eligibility read")
        return fetch(repo, number, fresh=fresh)

    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", failing)
    if fault == "drift":
        s.github.dependencies[13] = (11,)
    from auto_coder.execution_trace import EventKind, Outcome, get_trace_collector

    routing_pass = engine._family_routing_pass()
    collector = get_trace_collector()
    with collector.start_execution(product, "issue", 11, origin="worker") as execution:
        result = engine._route_registered_issue(product, 11, routing_pass=routing_pass)
    after = engine.issue_stage_routing.get(product, "implementation", 12)
    events = collector.get_snapshot(repository=product, item_type="issue", item_number=11).events
    (stage,) = [event for event in events if event.execution_id == execution.scope.execution_id and event.kind == EventKind.STAGE_RESULT and event.stage_id == "issue.specification-intake"]
    assert stage.outcome == Outcome.DEFERRED.value
    assert stage.facts == {"admission": "deferred", "reason": result.reason, "plan_id": s.plan.plan_id}
    assert result.failure_member == (11 if fault in {"member", "late_drift"} else None)
    assert result.status == "deferred" and result.retryable and not result.eligible
    assert engine.issue_stage_routing.get(product, "implementation", 11) is None
    assert s.sends == []
    if fault == "member":
        print("member receipt failure: sibling before=eligible, after=", "unchanged" if after == before else "ABSENT", "Issue reads=", dict(calls))
        assert "child 11 eligibility read" in result.reason
        assert after == before
        from unittest.mock import patch

        from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail

        with patch("auto_coder.dashboard.ui") as ui:
            _assert_required_stage_visible(_mounted_detail(ui, "issue", 11, product), "specification intake")
        # Fresh topology is repeated after the failed receipt, not reused.
        assert calls[(12, True)] == 4
        assert calls[(11, False)] == 1
        assert calls[(12, False)] == 2
    else:
        assert after is None
    # Failure cannot poison later routing or authorize duplicate work.
    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", fetch)
    s.github.dependencies[13] = (11, 12)
    recovered = engine._route_registered_issue(product, 11, routing_pass=routing_pass)
    assert recovered.eligible
    assert engine.issue_stage_routing.get(product, "implementation", 12) is not None
    assert engine.issue_stage_routing.get(product, "implementation", 12).generation == before.generation


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("entry", ["registered", "lane"])
@pytest.mark.parametrize("changed_member", [11, 12])
@pytest.mark.parametrize("preexisting", [False, True])
def test_projection_drift_revokes_all_family_rows_before_publication(tmp_path, monkeypatch, entry, changed_member, preexisting):
    import socket

    from auto_coder.issue_stage_routing import implementation_classification
    from auto_coder.managed_family_admission import managed_family_gate
    from auto_coder.managed_readiness_projection import ManagedReadinessProjection
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario

    def no_effect(*args, **kwargs):
        pytest.fail("External product effects are forbidden in the projection fixture")

    monkeypatch.setattr(socket.socket, "connect", no_effect)
    monkeypatch.setattr(socket, "create_connection", no_effect)
    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    monkeypatch.setattr(engine, "_process_single_candidate", no_effect)
    api = s.github.api_for

    def read_only(repo, **options):
        assert options.get("required_permissions", {}) in ({}, {"contents": "read"})
        return api(repo, **options)

    monkeypatch.setattr(s.github, "api_for", read_only)
    if preexisting:
        engine._route_registered_issue(product, 10)
        assert engine.issue_stage_routing.get(product, "implementation", 12) is not None
    else:
        assert engine.issue_stage_routing.get(product, "implementation", 12) is None
        if entry == "lane":
            gate = managed_family_gate(s.github, product, 11)
            assert gate.eligible
            engine.issue_stage_routing.reconcile(implementation_classification(product, 11, gate.generation, 0, True, ()))
    fetch = s.github.get_issue_dispatch_snapshot_strict
    nonfresh = Counter()
    # The lane also refreshes its row and classifies its target at intake.
    projection_read = 4 if entry == "lane" and changed_member == 11 else 2
    original_body = s.github.issues[changed_member]["body"]

    def drift(repo, number, *, fresh=False):
        if not fresh:
            nonfresh[number] += 1
            if number == changed_member and nonfresh[number] == projection_read:
                s.github.issues[number]["body"] = "## Objective\nChanged member objective during projection."
                s.github.issues[number]["updated_at"] = "2026-12-13T02:30:21Z"
        return fetch(repo, number, fresh=fresh)

    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", drift)
    published = []
    scheduled = []
    reconcile = engine.issue_stage_routing.reconcile
    schedule = ManagedReadinessProjection.schedule

    def publish(classification):
        published.append(classification)
        return reconcile(classification)

    def intent(self, plan, number, gate):
        scheduled.append(number)
        return schedule(self, plan, number, gate)

    monkeypatch.setattr(engine.issue_stage_routing, "reconcile", publish)
    monkeypatch.setattr(ManagedReadinessProjection, "schedule", intent)
    if entry == "registered":
        from auto_coder.execution_trace import EventKind, Outcome, get_trace_collector

        collector = get_trace_collector()
        with collector.start_execution(product, "issue", 10, origin="worker") as execution:
            assert engine._route_registered_issue(product, 10).status == "tracking"
        events = collector.get_snapshot(repository=product, item_type="issue", item_number=10).events
        (stage,) = [event for event in events if event.execution_id == execution.scope.execution_id and event.kind == EventKind.STAGE_RESULT and event.stage_id == "issue.specification-intake"]
        assert stage.outcome == Outcome.DEFERRED.value and stage.facts["admission"] == "tracking"
    else:
        outcomes = engine.pump_issue_implementation_lane(product, max_items=2)
        assert outcomes and all(outcome.status == "stale" for outcome in outcomes)
    assert nonfresh[changed_member] >= projection_read
    assert all(engine.issue_stage_routing.get(product, "implementation", n) is None for n in (11, 12))
    assert published == [] and scheduled == []
    assert s.sends == []
    assert managed_family_gate(s.github, product, 12).status == "blocked"
    # A later valid observation can still produce exactly the intended rows.
    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", fetch)
    s.github.issues[changed_member]["body"] = original_body
    engine._route_registered_issue(product, 10)
    assert {row.target_number for row in engine.issue_stage_routing.pending(product, "implementation")} == {11, 12}
    assert scheduled == [11, 12]


@pytest.mark.usefixtures("_use_real_commands")
def test_projection_revocation_does_not_consume_another_familys_observation(tmp_path, monkeypatch):
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario

    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    other = FamilyNative(s.plan.pair, 20, (21,))
    for field in ("issues", "parents", "children", "dependencies"):
        getattr(s.github, field).update(getattr(other, field))
    other_plan = s.authority.submit(product, 20, "independent-family", pair=s.plan.pair, capture_submission=True)
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    monkeypatch.setattr(engine, "_process_single_candidate", lambda *a, **k: pytest.fail("No provider dispatch is permitted"))
    fetch = s.github.get_issue_dispatch_snapshot_strict
    fresh_reads = Counter()
    projection_reads = 0

    def observe(repo, number, *, fresh=False):
        nonlocal projection_reads
        if fresh:
            fresh_reads[number] += 1
        elif number == 11:
            projection_reads += 1
            if projection_reads == 2:
                s.github.issues[11]["body"] = "## Objective\nChanged during the other family's bounded pass."
                s.github.issues[11]["updated_at"] = "2026-12-13T02:30:21Z"
        return fetch(repo, number, fresh=fresh)

    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", observe)
    routing_pass = engine._family_routing_pass()
    assert engine._route_registered_issue(product, 20, routing_pass=routing_pass).status == "tracking"
    assert (fresh_reads[20], fresh_reads[21]) == (2, 2)
    assert engine._route_registered_issue(product, 10, routing_pass=routing_pass).status == "tracking"
    assert all(engine.issue_stage_routing.get(product, "implementation", n) is None for n in (11, 12))
    assert engine._route_registered_issue(product, 20, routing_pass=routing_pass).plan_id == other_plan.plan_id
    assert (fresh_reads[20], fresh_reads[21]) == (2, 2)
    assert s.sends == []


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize(
    "failure_read,drift,expected",
    [(0, False, (11, 12)), (1, False, (11,)), (2, False, (11,)), (0, True, ()), (1, True, ()), (2, True, ())],
    ids=["healthy", "receipt-unavailable", "projection-unavailable", "healthy-drift", "receipt-unavailable-drift", "projection-unavailable-drift"],
)
def test_reconciliation_keeps_decision_evidence_after_member_failure(tmp_path, monkeypatch, failure_read, drift, expected):
    import socket

    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario

    def no_external_effect(*args, **kwargs):
        pytest.fail("External effects are forbidden in the reconciliation fixture")

    monkeypatch.setattr(socket.socket, "connect", no_external_effect)
    monkeypatch.setattr(socket, "create_connection", no_external_effect)
    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    authoritative = {n: s.gate(n) for n in (11, 12)}
    assert all(gate.eligible for gate in authoritative.values())
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    monkeypatch.setattr(engine, "_process_single_candidate", no_external_effect)
    api = s.github.api_for

    def read_only(repo, **options):
        assert options.get("required_permissions", {}) in ({}, {"contents": "read"})
        return api(repo, **options)

    monkeypatch.setattr(s.github, "api_for", read_only)
    assert engine.issue_stage_routing.pending(product, "implementation") == ()
    wakes = []
    monkeypatch.setattr(engine, "_wake_pending_work", lambda: wakes.append("wake"))
    fetch = s.github.get_issue_dispatch_snapshot_strict
    reads = Counter()

    def native(repo, number, *, fresh=False):
        reads[number, fresh] += 1
        if not fresh:
            if number == 12 and reads[number, fresh] == failure_read:
                raise RuntimeError("Isolated member 12 read unavailable")
            if drift and number == 11 and reads[number, fresh] == 2:
                s.github.issues[11]["body"] = "## Objective\nChanged after the stable decision observation."
                s.github.issues[11]["updated_at"] = "2026-12-13T12:30:21Z"
        return fetch(repo, number, fresh=fresh)

    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", native)

    async def inline_offload(call, *args, **kwargs):
        return call(*args, **kwargs)

    # Exercise the production reconciler deterministically; OS executor handoff
    # is a separate local runner limitation, not this test's correctness oracle.
    monkeypatch.setattr(asyncio, "to_thread", inline_offload)
    routed = asyncio.run(engine._reconcile_managed_families(product))
    rows = engine.issue_stage_routing.pending(product, "implementation")
    print("composed reconciliation:", failure_read, drift, "rows", tuple(row.target_number for row in rows), "wakes", len(wakes), "reads", dict(reads))
    assert tuple(row.target_number for row in rows) == expected
    assert len(wakes) == len(expected)
    assert routed == set(s.plan.member_numbers)
    assert {row.target_number: row.generation for row in rows} == {n: authoritative[n].generation for n in expected}
    assert engine.issue_stage_routing.pending(product, "review") == ()
    assert {n: reads[n, True] for n in (10, 11, 12, 13)} == {n: 2 for n in (10, 11, 12, 13)}
    assert s.sends == []
    with s.work._transaction() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='managed_readiness_projections'").fetchone()
        intents = tuple(row[0] for row in db.execute("SELECT issue FROM managed_readiness_projections ORDER BY issue")) if exists else ()
    assert intents == expected
    if drift:
        # The observed contradiction must be consumed here, before an effect fence.
        assert reads[11, False] == 2
        assert s.gate(11).status == s.gate(12).status == "blocked"
    else:
        assert s.gate(11).eligible
        # Remove the injected unavailable read before independently authorizing 12.
        monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", fetch)
        assert s.gate(12).eligible


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("kind", ["admission", "throttle", "transport"])
def test_projection_request_failure_keeps_checked_sibling_and_original_error(tmp_path, monkeypatch, kind):
    from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubRequestError
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario
    from tests.test_pending_work_resumption import _admission_deferral, _github_error

    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    expected = s.gate(11)
    assert expected.eligible
    if kind == "admission":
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
            if number == 12 and reads[number] == 2:
                raise failure
        return fetch(repo, number, fresh=fresh)

    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", native)
    with pytest.raises(GitHubRequestError) as caught:
        engine._route_registered_issue(product, 10)
    assert caught.value is failure
    (row,) = engine.issue_stage_routing.pending(product, "implementation")
    assert (row.target_number, row.generation) == (11, expected.generation)
    assert wakes == [1] and reads == Counter({11: 2, 12: 2})
    assert s.sends == []


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("signal_at", [None, 11, 12], ids=["unchanged", "early-projection", "late-projection"])
def test_reconciliation_rechecks_member_revisions_before_positive_publication(tmp_path, monkeypatch, signal_at):
    import socket

    from auto_coder.entity_invalidation import DurableInvalidationQueue
    from tests.test_managed_family_admission import PRODUCT as product
    from tests.test_managed_family_admission import Scenario

    def forbidden(*args, **kwargs):
        pytest.fail("External product effects are forbidden in this revision-fence fixture")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    s = Scenario(tmp_path, monkeypatch)
    s.adopt((11, 12))
    generations = {n: s.gate(n).generation for n in (11, 12)}
    invalidation_path = tmp_path / "observed-changes.sqlite3"
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(invalidation_path))
    engine = AutomationEngine(s.github, AutomationConfig(repo_name=product))
    monkeypatch.setattr(engine, "_process_single_candidate", forbidden)
    api = s.github.api_for

    def read_only(repo, **options):
        assert options.get("required_permissions", {}) in ({}, {"contents": "read"})
        return api(repo, **options)

    monkeypatch.setattr(s.github, "api_for", read_only)
    identity = EntityIdentity(product, "issue", 13)
    assert engine.invalidations.issue_change_revision(identity) == 0
    assert engine.issue_stage_routing.pending(product, "implementation") == ()
    reads = Counter()
    wakes = []
    monkeypatch.setattr(engine, "_wake_pending_work", lambda: wakes.append(1))
    fetch = s.github.get_issue_dispatch_snapshot_strict
    snapshots = {n: dict(raw) for n, raw in s.github.issues.items()}

    def native(repo, number, *, fresh=False):
        reads[number, fresh] += 1
        if number == signal_at and not fresh and reads[number, fresh] == 2:
            s.github.dependencies[13] = (11,)
            assert engine.invalidations.invalidate(identity, "relationship-change-during-projection", "issues", "edited")
            assert engine.invalidations.issue_change_revision(identity) == 1
        return fetch(repo, number, fresh=fresh)

    async def inline_offload(call, *args, **kwargs):
        return call(*args, **kwargs)

    monkeypatch.setattr(s.github, "get_issue_dispatch_snapshot_strict", native)
    monkeypatch.setattr(asyncio, "to_thread", inline_offload)
    assert asyncio.run(engine._reconcile_managed_families(product)) == set(s.plan.member_numbers)
    rows = engine.issue_stage_routing.pending(product, "implementation")
    expected = (11, 12) if signal_at is None else ()
    print("publication revision boundary:", signal_at, "rows", tuple(row.target_number for row in rows), "wakes", len(wakes), "Issue reads", dict(reads))
    assert tuple(row.target_number for row in rows) == expected
    assert len(wakes) == len(expected)
    assert {row.target_number: row.generation for row in rows} == {n: generations[n] for n in expected}
    assert s.github.issues == snapshots  # The signal changes relationships only.
    assert {n: reads[n, True] for n in (10, 11, 12, 13)} == {n: 2 for n in (10, 11, 12, 13)}
    with s.work._transaction() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='managed_readiness_projections'").fetchone()
        intents = tuple(row[0] for row in db.execute("SELECT issue FROM managed_readiness_projections ORDER BY issue")) if exists else ()
    assert intents == expected
    assert s.sends == []
    if signal_at is None:
        assert engine.invalidations.claim(product) is None
        return

    # Maintenance owns no invalidation claim: known revocation must leave the
    # real durable queue available for the normal changed-Issue consumer.
    retained = DurableInvalidationQueue(invalidation_path)
    assert retained.issue_change_revision(identity) == 1
    claim = retained.claim(product)
    assert claim is not None and claim.identity == identity
    assert retained.begin_processing(claim)
    deferred = engine.observe_managed_issue(product, 13, fresh_invalidation=True)
    assert deferred.status == "deferred" and deferred.retryable and not deferred.eligible
    assert s.gate(11).status == "deferred"
    # A new attributable change during processing must retain its follow-up.
    s.github.dependencies[13] = (11, 12)
    assert retained.invalidate(identity, "relationship-restored-during-processing", "issues", "edited")
    assert retained.complete(claim)
    followup = retained.claim(product)
    assert followup is not None and followup.identity == identity and followup.generation > claim.generation
    assert retained.begin_processing(followup)
    assert asyncio.run(engine._reconcile_managed_families(product)) == set(s.plan.member_numbers)
    rows = engine.issue_stage_routing.pending(product, "implementation")
    assert {row.target_number: row.generation for row in rows} == generations
    assert wakes == [1, 1]
    with s.work._transaction() as db:
        restored_intents = dict(db.execute("SELECT issue,generation FROM managed_readiness_projections"))
    assert restored_intents == generations
    assert not retained.complete(followup)
    assert retained.claim(product) is None
    assert retained.issue_change_revision(identity) == 2
    assert s.sends == []


@pytest.mark.asyncio
async def test_startup_drain_between_native_observations(family, monkeypatch):
    engine, native, plan = family
    children = native.get_direct_sub_issues_strict

    def drain_after_membership(*args, **kwargs):
        result = children(*args, **kwargs)
        engine.request_graceful_shutdown("SIGTERM")
        return result

    monkeypatch.setattr(native, "get_direct_sub_issues_strict", drain_after_membership)
    assert await engine._reconcile_managed_families(PRODUCT, startup=True) == set()
    assert native.calls == Counter(children=1)
    assert not engine._critical_operations
    assert ManagedFamilyStore().active(PRODUCT) == (plan,)
