"""Deliver a newly discovered intent-only Issue across real P and S histories."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from auto_coder.automation_config import Candidate, CandidateProcessingResult
from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.issue_dispatch import CandidateHandoff, DispatchOutcome, DispatchResult, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_implementation_service import IssueImplementationPorts, IssueImplementationRequest, IssueImplementationService
from auto_coder.managed_family_admission import managed_family_gate
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.managed_implementation_handoff import implementation_prompt
from auto_coder.managed_issue_intake import ManagedIssueIntake
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository
from tests.test_managed_issue_projection import ProjectionGitHub
from tests.test_managed_specification_workflow import FamilyScenario
from tests.test_managed_work_settlement import coordinator
from tests.test_role_merge_controller import ProductController
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_product_verification import ProductGit, ProductScenario
from tests.test_terminal_specification_cleanup import TerminalPlanning, native_transport

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class AdoptedProduct(ProductScenario):
    """Use the same repositories, native Issue, and ordered state throughout."""

    def __init__(self, family, directory, adoption):
        self.path = directory
        self.p, self.s = family.p, family.s
        self.product_sha = self.target = family.product_head
        self.work = WorkStateStore()
        self.adoption = adoption
        self.ledger = WorkflowPrBindingRepository(PRODUCT)
        family.github.product_pr = {
            "number": 31,
            "title": "Expose outcome 17",
            "base": {"ref": "main", "repo": {"full_name": PRODUCT, "id": PAIR.implementation.repository_id}},
            "head": {"ref": "product-17", "repo": {"full_name": PRODUCT, "id": PAIR.implementation.repository_id}},
        }
        self.github = ProductGit(self, family.github)
        self.github._credential_for = self.credential

    @staticmethod
    def credential(repository, permissions):
        assert (repository, permissions) == (PRODUCT, {"contents": "write"})
        return ControllerCredential("product-fixture", "personal", repository=PRODUCT)

    def contracts(self):
        return ManagedImplementationContracts(self.github, work=self.work)

    def reviewed(self, contract):
        assert contract.adoption == self.adoption
        assert git(self.p, "diff", "--name-only", self.product_sha, self.github.pr["head"]["sha"]) == "outcomes.py"
        assert [item.text for item in contract.artifact.manifest.requirements] == ["Expose OUTCOME_17 with value 17 in outcomes.py."]
        assert "OUTCOME_17 = 17" in git(self.p, "show", self.github.pr["head"]["sha"] + ":outcomes.py").splitlines()
        return super().reviewed(contract)


@pytest.mark.asyncio
async def test_new_issue_delivers_verified_product_pr_and_settles_owned_specification(tmp_path, monkeypatch):
    family = FamilyScenario(tmp_path, monkeypatch, (), {}, root=17)
    family.config.ISSUE_ALLOWLIST = [7001]
    issue = family.github.issues[17]
    issue.update(created_at=issue["updated_at"], labels=[])
    original_body = issue["body"]
    assert "## Requirements" not in original_body and "Initial Implementation Prompt" not in original_body
    ManagedIssueIntake().activate(PRODUCT, since=datetime(2026, 11, 1, tzinfo=timezone.utc))
    first = family.engine._process_single_candidate_unified(PRODUCT, Candidate("issue", dict(issue), 0), family.config)
    assert not first.success and "adoption" in first.target_reason, first
    work = WorkStateStore()
    assert work.work(PRODUCT, 17).adopted is None
    assert WorkflowPrBindingRepository(PRODUCT).implementation_history(17) == ()
    assert family.planning.pulls.keys() == {61} and not family.engine.issue_stage_routing.pending(PRODUCT, "implementation")
    assert git(family.p, "rev-parse", "main") == family.product_head
    await family.engine._reconcile_registered_planning_prs(PRODUCT)
    await family.engine._advance_registered_specification_merges(PRODUCT)
    family.engine._route_issue_stages_authoritatively(PRODUCT, 17, issue)
    assert family.engine.issue_stage_routing.get(PRODUCT, "implementation", 17)
    adoption = work.work(PRODUCT, 17).adopted
    assert adoption and adoption.commit == git(family.s, "rev-parse", "planned")
    assert family.sends and adoption.path == "changes/17.md"

    product = AdoptedProduct(family, tmp_path, adoption)

    def implement(_retry):
        attempt = IssueAttemptIdentity(*PRODUCT.split("/"), 17, "implement-17")
        provider_claim = IssueDispatchGuard().reserve(attempt, CandidateHandoff("local-codex", "local"))
        assert provider_claim.admitted
        bound = ManagedImplementationContracts(family.github).resolve_attempt(PRODUCT, 17, attempt.implementation_attempt_id, incarnation=provider_claim.claim_incarnation)
        assert bound.adoption == adoption
        prompt = implementation_prompt(bound, publication_head="product-17")
        assert "Expose OUTCOME_17 with value 17 in outcomes.py." in prompt
        assert f"{SPEC}/blob/{adoption.commit}/{adoption.path}" in prompt
        return CandidateProcessingResult(type="issue", number=17, success=True, dispatch_result=DispatchResult(attempt, DispatchOutcome.LOCAL_ACCEPTED))

    routing = family.engine.issue_stage_routing
    slots = ImplementationSlotRepository(PRODUCT, 1, tmp_path / "slots.json")
    ports = IssueImplementationPorts(lambda: managed_family_gate(family.github, PRODUCT, 17).generation, implement, lambda: False, github_client=family.github, reconcile_after_dispatch=False)
    result = IssueImplementationService(routing, slots).execute(IssueImplementationRequest(PRODUCT, 17, routing.get(PRODUCT, "implementation", 17).generation), ports)
    assert result.success, result.actions
    outcome_source = git(family.p, "show", "main:outcomes.py") + "\nOUTCOME_17 = 17\n"
    with monkeypatch.context() as product_patch:
        sender = ProductController(tmp_path, product_patch, env=product, changes={"outcomes.py": outcome_source})
        assert sender.contract.adoption == adoption
        assert (sender.contract.binding.repository, sender.contract.binding.members, sender.contract.binding.pr_number) == (PRODUCT, (17,), 31)
        assert sender.contract.navigation() in product.github.pr["body"]
        product.github.conclusion = "failure"
        assert not sender.run() and not sender.sends
        assert not work.work(PRODUCT, 17).terminal
        product.github.conclusion = "success"
        assert sender.run() and sender.sends == [sender.head]
        assert sender.head in product.github.native_reads
    delivered = work.work(PRODUCT, 17).terminal
    assert delivered.target.kind == "pr" and delivered.target.pr_number == 31
    assert delivered.result_sha == git(family.p, "rev-parse", "main")
    assert "OUTCOME_17 = 17" in git(family.p, "show", "main:outcomes.py")
    assert not git(family.p, "log", "--format=%H", "--all", "--", adoption.path)

    cleanup = TerminalPlanning(family, pr_number=62)
    native_transport(cleanup, monkeypatch)
    projection = ProjectionGitHub(PRODUCT, PAIR.implementation.repository_id, 17)
    projection.issue = issue
    state = SimpleNamespace(work=work, ledger=product.ledger, s=family.s, path=tmp_path)
    settled = coordinator(state, cleanup, projection).advance(PRODUCT, 17)
    assert settled.verified_product_delivery and settled.workflow_settled, settled.reason
    assert issue["state_reason"] == "completed" and issue["body"] == original_body
    assert git(family.s, "diff", "--name-status", adoption.commit, "planned") == "D\tchanges/17.md"
    assert "Expose OUTCOME_17 with value 17 in outcomes.py." in git(family.s, "show", f"{adoption.commit}:{adoption.path}")
    assert len(projection.comments) == len(cleanup.sends) == cleanup.creations == 1
    for link in (f"{PRODUCT}/pull/31", f"{PRODUCT}/commit/{delivered.result_sha}", f"{SPEC}/pull/61", f"{SPEC}/blob/{adoption.commit}/{adoption.path}", f"{SPEC}/pull/62", f"{SPEC}/commit/{settled.cleanup.record.result_sha}"):
        assert link in projection.comments[0]["body"]
    assert coordinator(state, cleanup, projection).advance(PRODUCT, 17).workflow_settled
    assert len(projection.comments) == len(cleanup.sends) == cleanup.creations == 1
