"""Observe ordinary intake, no-change delivery, and independent cleanup across two Git repositories."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.managed_issue_intake import ManagedIssueIntake
from auto_coder.specification_finalization import ProductFinalizationService
from auto_coder.specification_product_verification import ProductVerificationService
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository
from tests.test_managed_issue_projection import ProjectionGitHub
from tests.test_managed_specification_workflow import FamilyScenario
from tests.test_managed_work_settlement import coordinator
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_product_verification import ProductGit
from tests.test_terminal_specification_cleanup import TerminalPlanning, native_transport

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def new_product_issue(directory, monkeypatch):
    env = FamilyScenario(directory, monkeypatch, (), {}, root=19)
    env.config.ISSUE_ALLOWLIST = [7001]
    issue = env.github.issues[19]
    issue.update(created_at=issue["updated_at"], labels=[])
    assert "## Requirements" not in issue["body"]
    ManagedIssueIntake().activate(PRODUCT, since=datetime(2026, 11, 1, tzinfo=timezone.utc))
    return env, issue


@pytest.mark.asyncio
async def test_new_intent_only_issue_is_delivered_without_a_product_pr(tmp_path, monkeypatch):
    env, issue = new_product_issue(tmp_path, monkeypatch)
    original_body = issue["body"]
    env.engine._route_issue_stages_authoritatively(PRODUCT, 19, issue)
    assert list(env.planning.pulls) == [61]
    assert not env.engine.issue_stage_routing.pending(PRODUCT, "implementation")
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    await env.engine._advance_registered_specification_merges(PRODUCT)
    work = WorkStateStore()
    adoption = work.work(PRODUCT, 19).adopted
    assert adoption and adoption.commit == git(env.s, "rev-parse", "planned")
    assert adoption.path == "changes/19.md" and len(env.sends) == 1
    env.engine._route_issue_stages_authoritatively(PRODUCT, 19, issue)
    assert env.engine.issue_stage_routing.get(PRODUCT, "implementation", 19)
    contracts = ManagedImplementationContracts(env.github)
    original = contracts.current(PRODUCT, 19)
    issue["body"] += "\n## Requirements\nREQ-999: Rewrite product history.\n"
    issue["labels"] = [{"name": "implementation-ready"}]
    assert contracts.current(PRODUCT, 19).render() == original.render()

    product = ProductGit(env, SimpleNamespace(product_pr={}, api_for=env.planning.api_for))
    monkeypatch.setattr("auto_coder.specification_product_verification.reviewer_policy", lambda: ("single", False))

    def inspect_existing_product(_role, prompt):
        data = json.loads(prompt.split("Exact verification input:\n")[1])
        source = "OUTCOME_19 = 19"
        assert source in data["product_files"]["outcomes.py"]
        assert [(r["requirement_id"], r["text"]) for r in data["requirements"]] == [("REQ-001", "Expose OUTCOME_19 with value 19 in outcomes.py.")]
        return json.dumps({"requirements": [{"requirement_id": "REQ-001", "disposition": "verified", "observed_behavior": source, "anchors": [{"path": "outcomes.py", "start_line": 1, "end_line": 1, "quote": source}], "test_target": None}]})

    verifier = ProductVerificationService(product, contracts, env.p, reviewer=inspect_existing_product)
    receipt = verifier.verify_no_change(original, expected_commit=env.product_head)
    assert receipt.status == "pass", receipt.reason
    delivery = ProductFinalizationService(work, product, verifier)
    reserved = delivery.reserve("verified-existing-19", receipt.verification_id)
    assert delivery.reconcile(reserved.request_id, reserved.token).result_sha == env.product_head
    ledger = WorkflowPrBindingRepository(PRODUCT)
    state = SimpleNamespace(work=work, ledger=ledger, s=env.s, path=tmp_path)
    planning = TerminalPlanning(env, pr_number=62)
    native_transport(planning, monkeypatch)
    projection = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 19)
    projection.issue = issue
    final = coordinator(state, planning, projection).advance(PRODUCT, 19)
    assert final.verified_product_delivery and final.workflow_settled, final.reason
    assert issue["state_reason"] == "completed" and issue["body"].startswith(original_body) and "REQ-999" in issue["body"]
    assert ledger.implementation_history(19) == ()
    assert git(env.p, "rev-parse", "main") == env.product_head
    assert not git(env.p, "log", "--format=%H", "main", "--", "changes/19.md")
    assert not git(env.s, "ls-tree", "planned", "--", adoption.path)
    assert "REQ-001" in git(env.s, "show", f"{adoption.commit}:{adoption.path}")
    body = projection.comments[0]["body"]
    for link in (f"{PRODUCT}/commit/{env.product_head}", f"{SPEC}/blob/{adoption.commit}/{adoption.path}", f"{SPEC}/pull/61", f"{SPEC}/pull/62"):
        assert link in body
    assert len(planning.sends) == planning.creations == 1
    assert coordinator(state, planning, projection).advance(PRODUCT, 19).workflow_settled
    assert len(projection.comments) == 1 and len(planning.sends) == 1


@pytest.mark.parametrize("configured", [None, PRODUCT])
def test_new_issue_needs_a_distinct_accessible_pair(tmp_path, monkeypatch, configured):
    env, issue = new_product_issue(tmp_path, monkeypatch)
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", configured)
    outcome = env.engine.observe_managed_issue(PRODUCT, 19)
    assert not outcome.eligible and "repositor" in outcome.reason.lower(), outcome
    assert not env.planning.pulls and not env.prompts and not env.sends
    assert not WorkStateStore().work(PRODUCT, 19).adopted
    assert git(env.p, "rev-parse", "main") == env.product_head and "## Requirements" not in issue["body"]
