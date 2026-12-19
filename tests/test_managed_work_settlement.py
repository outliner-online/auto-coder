"""Exercise actual ordered product delivery, planning cleanup and original-Issue projection."""

from types import SimpleNamespace

import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.managed_work_settlement import ManagedWorkSettlementService
from auto_coder.merge_operation_adapter import AdapterOutcomeKind
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_issue_projection import ProjectionGitHub
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_product_merge import Scenario as ProductMergeScenario
from tests.test_specification_product_verification import ProductScenario
from tests.test_terminal_specification_cleanup import TerminalPlanning, decide_no_change, native_transport, service

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def coordinator(env, planning, product):
    return ManagedWorkSettlementService(product, cleanup=service(env, planning), ledger_for=lambda repo: env.ledger if repo == PRODUCT else pytest.fail("Product projection requested a foreign PR ledger"))


def test_preclosed_product_issue_projects_verified_delivery_while_cleanup_is_blocked(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        env = ProductMergeScenario(tmp_path, patch)
        original_spec = env.adoption.commit
        env.policy().capture_approval(PRODUCT, 31, env.head)
        assert env.send().kind is AdapterOutcomeKind.INDETERMINATE
        decision = env.policy().reconcile(PRODUCT, 31).decision
    assert decision and git(env.s, "rev-parse", "planned") == original_spec
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17, already_closed=True)
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    planning.check = "failure"
    pending = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert pending.verified_product_delivery and not pending.cleanup_settled and not pending.workflow_settled, pending.reason
    assert not planning.sends and planning.creations == 1
    assert len(product.comments) == 1, pending.reason
    text = product.comments[0]["body"]
    assert f"{PRODUCT}/pull/31" in text and f"{PRODUCT}/commit/{decision.result_sha}" in text
    assert f"{SPEC}/pull/{env.adoption.pr_number}" in text and f"{SPEC}/blob/{original_spec}/changes/17.md" in text
    assert f"{SPEC}/pull/{planning.pr['number']}" in text
    assert not [w for w in product.writes if w[0] == "close"]
    check = coordinator(env, planning, product).read(PRODUCT, 17)
    assert check.verified_product_delivery and not check.workflow_settled
    planning.check = "success"
    assert service(env, planning).advance(PRODUCT, 17).settled
    # A native close and an earlier provisional comment cannot certify a later cleanup.
    intermediate = coordinator(env, planning, product).read(PRODUCT, 17)
    assert intermediate.verified_product_delivery and intermediate.cleanup_settled and not intermediate.workflow_settled
    settled = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert settled.verified_product_delivery and settled.workflow_settled, settled.reason
    assert len(product.comments) == 1 and len(planning.sends) == 1
    assert f"{SPEC}/commit/{settled.cleanup.record.result_sha}" in product.comments[0]["body"]
    assert git(env.s, "ls-tree", "planned", "--", "changes/17.md") == ""
    assert "REQ-001" in git(env.s, "show", original_spec + ":changes/17.md")
    writes = list(product.writes)
    assert coordinator(env, planning, product).advance(PRODUCT, 17).workflow_settled
    assert product.writes == writes and planning.creations == len(planning.sends) == 1
    product.reopen()
    before = git(env.p, "rev-parse", "main")
    reverted = git(env.p, "commit-tree", git(env.p, "rev-parse", env.base + "^{tree}"), "-p", before, data="Revert delivered change")
    git(env.p, "update-ref", "refs/heads/main", reverted, before)
    manual = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert manual.projection.status == "reopened" and manual.verified_product_delivery and manual.terminal == decision
    assert manual.projection.closure_confirmed and not [w for w in product.writes if w[0] == "close"]
    assert git(env.p, "rev-parse", "main") == reverted and env.work.work(PRODUCT, 17).terminal == decision


@pytest.mark.parametrize("kind", ["no_change", "cancel_before_adoption", "cancel_after_adoption"])
def test_ordered_no_change_and_cancellation_keep_distinct_delivery_and_close_receipts(tmp_path, monkeypatch, kind):
    env = ProductScenario(tmp_path)
    issue = 24 if kind == "cancel_before_adoption" else 17
    SpecificationPairStore().bind(issue, "initial-submission", PAIR)
    decision = decide_no_change(env, monkeypatch) if kind == "no_change" else env.work.cancel(PRODUCT, issue, "approved-cancellation", "Owner withdrew the old work")
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, issue)
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    public = coordinator(env, planning, product)
    result = public.advance(PRODUCT, issue)
    assert result.terminal == decision and result.workflow_settled, result.reason
    assert result.verified_product_delivery == (kind == "no_change")
    assert result.cleanup.status == ("no_artifact" if issue == 24 else "merged")
    assert planning.creations == len(planning.sends) == int(issue != 24)
    assert [w for w in product.writes if w[0] == "close"] == [("close", issue, "completed" if kind == "no_change" else "not_planned")]
    assert not [binding for binding in env.ledger.implementation_history(issue)]
    assert len(product.comments) == 1
    assert (f"{PRODUCT}/commit/{decision.result_sha}" if kind == "no_change" else decision.reason) in product.comments[0]["body"]
    assert public.read(PRODUCT, issue).workflow_settled


def test_unverified_manual_close_does_not_invoke_cleanup_or_modify_issue(tmp_path):
    env = ProductScenario(tmp_path)
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17, already_closed=True)
    planning = TerminalPlanning(env)
    result = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert result.managed and not result.verified_product_delivery and not result.workflow_settled
    assert not planning.creations and not product.writes and not env.work.work(PRODUCT, 17).terminal


def test_cancelled_child_never_supplies_success_to_legacy_parent_completion(tmp_path, monkeypatch):
    env = ProductScenario(tmp_path)
    env.work.cancel(PRODUCT, 17, "owner-cancel", "Cancelled child")
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17, already_closed=True)
    planning = TerminalPlanning(env)
    public = coordinator(env, planning, product)
    monkeypatch.setattr("auto_coder.managed_work_settlement.ManagedWorkSettlementService", lambda client: public)
    engine = object.__new__(AutomationEngine)
    engine.github = product
    parent = {"number": 4, "state": "open", "labels": [{"name": "implementation-ready"}]}
    monkeypatch.setattr(engine, "_fetch_authoritative_decomposition_set", lambda *_: (parent, [{"number": 17, "state": "closed"}]))
    monkeypatch.setattr(engine, "_get_decomposition_validator", lambda _: SimpleNamespace(identity=lambda *_: "current"))
    closed, reason = engine._complete_container_parent(PRODUCT, 4, SimpleNamespace(verdict="READY", identity="current"), {})
    assert not closed and "verified product delivery" in reason and not product.writes


def test_manual_reopen_removes_queued_standalone_lanes_without_reimplementation(tmp_path, monkeypatch):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.issue_stage_routing import IssueStageRoutingStore, LaneClassification
    from tests.issue_execution_support import adopt_issue

    accepted = adopt_issue(PRODUCT, 17)
    engine = AutomationEngine(accepted.github, AutomationConfig(repo_name=PRODUCT))
    engine.issue_stage_routing = IssueStageRoutingStore(tmp_path / "routing.db")
    for stage in ("review", "implementation"):
        engine.issue_stage_routing.reconcile(LaneClassification(PRODUCT, stage, 17, "older", 0, True))
    work = WorkStateStore()
    terminal = work.cancel(PRODUCT, 17, "owner-cancel", "Owner request")
    engine._route_standalone_issue(PRODUCT, accepted.github.issues[17])
    assert all(engine.issue_stage_routing.get(PRODUCT, stage, 17) is None for stage in ("review", "implementation"))
    assert work.work(PRODUCT, 17).terminal == terminal


def test_delivery_survives_lost_projection_response_and_concurrent_restart(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    env = ProductScenario(tmp_path)
    decision = decide_no_change(env, monkeypatch)
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17)
    product.lose_create = True
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    first = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert first.terminal == decision and first.verified_product_delivery and first.cleanup_settled
    assert not first.workflow_settled and first.projection.status == "pending", first.reason
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: coordinator(env, planning, product).advance(PRODUCT, 17), range(2)))
    assert all(r.workflow_settled and r.terminal == decision for r in results), [r.reason for r in results]
    assert planning.creations == len(planning.sends) == 1
    assert [w[0] for w in product.writes].count("create") == 1
    assert [w[0] for w in product.writes].count("close") == 1
    assert len(product.comments) == 1


def test_withdrawn_amendment_remains_linked_without_replacing_adopted_history(tmp_path, monkeypatch):
    env = ProductScenario(tmp_path)
    previous = env.adoption
    ledger = env.work.specification(previous.adoption_id).binding
    from dataclasses import replace

    proposal = replace(ledger, binding_id="new-proposal", publication_attempt="amendment", head_ref="amendment", pr_number=85)
    env.work.register(proposal, PAIR, {17: env.work.work(PRODUCT, 17).generation})
    assert env.work.withdraw(proposal.binding_id, "Owner withdrew the proposed amendment")
    env.work.cancel(PRODUCT, 17, "cancel", "Owner withdrew the work")
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17)
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    result = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert result.workflow_settled and not result.verified_product_delivery, result.reason
    assert f"{SPEC}/pull/85" in product.comments[0]["body"]
    assert f"{SPEC}/blob/{previous.commit}/changes/17.md" in product.comments[0]["body"]
    assert env.work.history(PRODUCT, 17) == (previous,)


def test_successor_link_updates_the_reopened_predecessor_without_touching_new_issue(tmp_path, monkeypatch):
    from auto_coder.managed_work_disposition import ManagedWorkDisposition
    from tests.test_managed_work_disposition import OperatorNative

    env = ProductScenario(tmp_path)
    pairs = SpecificationPairStore()
    pairs.bind(17, "submitted", PAIR)
    native = OperatorNative(PAIR)
    operator = ManagedWorkDisposition(native, work=env.work, pairs=pairs)
    decision = operator.cancel(PRODUCT, 17, "withdrawn", "Revisit in a new Issue")
    assert decision.status == "cancelled"
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17)
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    public = coordinator(env, planning, product)
    assert public.advance(PRODUCT, 17).workflow_settled
    product.reopen()
    edge = operator.register_successor(PRODUCT, 17, 48, "explicit-successor")
    result = public.advance(PRODUCT, 17)
    assert result.projection.status == "reopened" and result.workflow_settled, result.reason
    assert edge.issue_url in product.comments[0]["body"] and len(product.comments) == 1
    assert [w[0] for w in product.writes].count("close") == 1
    new = public.read(PRODUCT, 48)
    assert new.managed and not new.verified_product_delivery and not new.workflow_settled
    assert env.work.work(PRODUCT, 48).adopted is None and env.work.predecessor_url(PRODUCT, 48) == edge.prior_url
    assert planning.creations == 1 and len(planning.sends) == 1


def test_first_projection_rejects_replacement_of_pinned_native_issue(tmp_path, monkeypatch):
    from auto_coder.managed_work_disposition import ManagedWorkDisposition
    from tests.test_managed_work_disposition import OperatorNative

    env = ProductScenario(tmp_path)
    pairs = SpecificationPairStore()
    pairs.bind(17, "submitted", PAIR)
    ManagedWorkDisposition(OperatorNative(PAIR), work=env.work, pairs=pairs).cancel(PRODUCT, 17, "withdraw", "Cancelled")
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17)
    product.issue["id"] += 1
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    result = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert result.projection.status == "conflict" and not result.workflow_settled and not product.writes
    assert env.work.work(PRODUCT, 17).terminal.kind == "cancelled"


def test_product_status_remains_publishable_during_planning_outage(tmp_path, monkeypatch):
    env = ProductScenario(tmp_path)
    decision = decide_no_change(env, monkeypatch)
    product = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17)
    planning = TerminalPlanning(env)
    with monkeypatch.context() as offline:

        def unavailable(*args, **kwargs):
            raise TimeoutError("Specification repository is offline")

        offline.setattr(planning, "api_for", unavailable)
        pending = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert pending.terminal == decision and pending.verified_product_delivery and not pending.workflow_settled
    assert pending.projection.status == "confirmed" and not pending.projection.settlement_confirmed
    assert product.issue["state"] == "open" and len(product.comments) == 1
    assert f"{PRODUCT}/commit/{decision.result_sha}" in product.comments[0]["body"]
    assert not planning.sends and not planning.creations
    native_transport(planning, monkeypatch)
    actual = coordinator(env, planning, product).advance(PRODUCT, 17)
    assert actual.workflow_settled and actual.terminal == decision and len(product.comments) == 1
