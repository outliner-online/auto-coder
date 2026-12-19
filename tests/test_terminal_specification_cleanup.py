"""Drive ordered product decisions and cleanup through separate real Git histories."""

import json

import httpx
import pytest

from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.merge_operation_adapter import AdapterOutcomeKind
from auto_coder.merge_operation_state import MergeOperationIdentity, MergeOperationStore
from auto_coder.planning_pr_observer import PlanningPrObservationStore, PlanningPrObserver
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.specification_cleanup import SpecificationCleanupService
from auto_coder.specification_cleanup_state import CleanupStore
from auto_coder.specification_finalization import ProductFinalizationService
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.util.gh_cache import PullRequestMergeRoutes
from auto_coder.util.github_request_outcome import DiagnosticTransport
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_cleanup_publication import CleanupGitHub
from tests.test_specification_product_merge import Scenario as ProductMergeScenario
from tests.test_specification_product_verification import ProductScenario

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class TerminalPlanning(CleanupGitHub):
    def __init__(self, env, *, pr_number=61):
        super().__init__(env.s)
        self.next_pr_number = pr_number
        self.api.repos.get = lambda *_: {"full_name": SPEC, "id": PAIR.specification.repository_id, "allow_squash_merge": True}
        self.api.repos.get_branch = lambda owner, repo, branch: {"name": branch, "protected": False}
        self.sends = []
        self.offline = False
        self.lose_merge_response = False
        self.check = "success"

    def get_pull_request_metadata_strict(self, repository, number):
        if self.offline:
            raise OSError("Planning readback unavailable")
        return super().get_pull_request_metadata_strict(repository, number)

    def _credential_for(self, repository, permissions):
        assert (repository, permissions) == (SPEC, {"contents": "write"})
        return ControllerCredential("planning-controller", "personal", repository=SPEC)

    def get_pr_automation_history_strict(self, repository, number):
        head = self.get_pull_request_metadata_strict(repository, number)["head"]["sha"]
        return PRCommitHistory(head, 1, (PRCommit(head, git(self.path, "log", "-1", "--format=%B", head)),))

    def get_pr_merge_routes_strict(self, repository, number):
        head = self.get_pull_request_metadata_strict(repository, number)["head"]["sha"]
        return PullRequestMergeRoutes(repository, number, head, (), False, False)

    def get_pr_review_threads_strict(self, repository, number):
        assert (repository, number) == (SPEC, self.pr["number"])
        return []

    def get_pr_reviews_strict(self, repository, number, *, require_complete):
        assert require_complete
        return self.get_pr_review_threads_strict(repository, number)

    def get_check_runs_for_ref_strict(self, repository, sha):
        assert repository == SPEC
        return [{"name": "planning-format", "head_sha": sha, "status": "completed", "conclusion": self.check}]

    def merge_request(self, request):
        number = self.pr["number"]
        head = self.pr["head"]["sha"]
        assert (request.method, request.url.path) == ("PUT", f"/repos/{SPEC}/pulls/{number}/merge")
        assert json.loads(request.content) == {"sha": head, "merge_method": "squash"}
        self.sends.append((SPEC, number, head))
        before = git(self.path, "rev-parse", "planned")
        merged = git(self.path, "commit-tree", git(self.path, "rev-parse", head + "^{tree}"), "-p", before, data="Integrate terminal cleanup")
        git(self.path, "update-ref", "refs/heads/planned", merged, before)
        self.pr.update(state="closed", merged=True, merge_commit_sha=merged)
        if self.lose_merge_response:
            self.offline = True
            raise httpx.ReadError("Merge response lost", request=request)
        return httpx.Response(200, json={"merged": True, "sha": merged}, request=request)


def service(env, planning):
    return SpecificationCleanupService(planning, store=CleanupStore(WorkStateStore(env.work.path)), operations=MergeOperationStore(env.path / "cleanup-merges.db"), checkout_for=lambda identity: env.s if identity == PAIR.specification else pytest.fail("Unexpected product checkout"))


def native_transport(planning, monkeypatch):
    client = httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(planning.merge_request)))
    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: client)


def decide_no_change(env, monkeypatch):
    monkeypatch.setattr("auto_coder.specification_product_verification.reviewer_policy", lambda: ("single", False))
    env.responses = [env.evidence()]
    proof = env.verifier().verify_no_change(env.contracts().current(PRODUCT, 17), expected_commit=env.target)
    assert proof.status == "pass", proof.reason
    final = ProductFinalizationService(env.work, env.github, env.verifier(), MergeOperationStore(env.path / "product-merges.db"))
    claim = final.reserve("verified-no-change", proof.verification_id)
    return final.reconcile(claim.request_id, claim.token)


@pytest.mark.parametrize("kind", ["product", "no_change", "cancelled"])
def test_terminal_decision_drives_only_the_owned_deletion_and_preserves_both_histories(tmp_path, monkeypatch, kind):
    if kind == "product":
        with monkeypatch.context() as product_patch:
            env = ProductMergeScenario(tmp_path, product_patch)
            initial_s = git(env.s, "rev-parse", "planned")
            env.policy().capture_approval(PRODUCT, 31, env.head)
            assert env.send().kind is AdapterOutcomeKind.INDETERMINATE
            terminal = env.policy().reconcile(PRODUCT, 31).decision
            assert terminal.target.kind == "pr" and git(env.s, "rev-parse", "planned") == initial_s
    else:
        env = ProductScenario(tmp_path)
        terminal = env.work.cancel(PRODUCT, 17, "owner-cancel", "Author withdrew the work") if kind == "cancelled" else decide_no_change(env, monkeypatch)
    tip_p = git(env.p, "rev-parse", "main")
    (env.s / "changes/19.md").write_text("Sibling requirements\n")
    git(env.s, "add", "changes/19.md")
    git(env.s, "commit", "-qm", "Describe unrelated sibling")
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    result = service(env, planning).advance(PRODUCT, 17)
    assert result.status == "merged", result.reason
    assert result.settled and result.record.terminal == terminal
    assert f"{SPEC}/blob/{env.adoption.commit}/changes/17.md" in planning.pr["body"]
    assert f"{SPEC}/pull/{env.adoption.pr_number}" in planning.pr["body"]
    assert result.record.result_sha == git(env.s, "rev-parse", "planned")
    assert git(env.s, "ls-tree", "planned", "changes/17.md") == ""
    assert git(env.s, "show", "planned:changes/19.md") == "Sibling requirements"
    assert "REQ-002" in git(env.s, "show", env.adoption.commit + ":changes/17.md")
    assert git(env.p, "rev-parse", "main") == tip_p and not git(env.p, "log", "--oneline", "main", "--", "changes/17.md")
    assert service(env, planning).advance(PRODUCT, 17) == result
    assert planning.creations == len(planning.sends) == 1
    assert WorkflowPrBindingRepository(SPEC).get_by_pr(planning.pr["number"]).binding.state == "superseded"
    assert service(env, planning).operations.get(MergeOperationIdentity("https://api.github.com", PRODUCT, planning.pr["number"])) is None


def test_lost_create_and_lost_merge_reopen_exactly_one_effect_then_report_restoration(tmp_path, monkeypatch):
    env = ProductScenario(tmp_path)
    terminal = env.work.cancel(PRODUCT, 17, "cancel", "Author cancelled")
    planning = TerminalPlanning(env)
    planning.lose_create_response = True
    native_transport(planning, monkeypatch)
    first = service(env, planning).advance(PRODUCT, 17)
    assert first.status == "unknown" and not first.settled, first.reason
    planning.hidden = True
    assert not service(env, planning).advance(PRODUCT, 17).settled
    assert planning.creations == 1 and not planning.sends
    planning.hidden = False
    planning.check = "failure"
    blocked = service(env, planning).advance(PRODUCT, 17)
    assert not blocked.settled and not planning.sends, blocked.reason
    binding = WorkflowPrBindingRepository(SPEC).get_by_pr(planning.pr["number"]).binding
    planning.check = "success"
    seen = PlanningPrObserver(planning, PlanningPrObservationStore(PRODUCT)).observe(binding)
    planning.lose_merge_response = True
    pending = service(env, planning).advance(PRODUCT, 17, seen)
    assert not pending.settled and pending.record.attempt, pending.reason
    assert env.work.work(PRODUCT, 17).terminal == terminal
    service(env, planning).operations.recover_after_restart()
    assert not service(env, planning).advance(PRODUCT, 17, seen).settled
    planning.offline = False
    result = service(env, planning).advance(PRODUCT, 17, seen)
    assert result.status == "merged" and result.settled, result.reason
    assert len(planning.sends) == planning.creations == 1
    prior = result.record.result_sha
    restored = git(env.s, "commit-tree", git(env.s, "rev-parse", env.adoption.commit + "^{tree}"), "-p", prior, data="Restore prior artifact")
    git(env.s, "update-ref", "refs/heads/planned", restored, prior)
    conflict = service(env, planning).advance(PRODUCT, 17, seen)
    assert conflict.status == "conflict" and not conflict.settled and conflict.record.discrepancy
    assert conflict.record.result_sha == prior and env.work.work(PRODUCT, 17).terminal == terminal
    assert git(env.s, "rev-parse", "planned") == restored and len(planning.sends) == planning.creations == 1


def test_native_absence_and_cancellation_before_adoption_do_not_create_empty_pr(tmp_path):
    env = ProductScenario(tmp_path)
    planning = TerminalPlanning(env)
    unmanaged = service(env, planning).advance(PRODUCT, 17)
    assert not unmanaged.settled and not env.work.work(PRODUCT, 17).terminal
    SpecificationPairStore().bind(22, "submission-22", PAIR)
    env.work.cancel(PRODUCT, 22, "accepted-withdrawal", "Cancelled before adoption")
    assert service(env, planning).advance(PRODUCT, 22).status == "no_artifact"
    git(env.s, "rm", "changes/17.md")
    git(env.s, "commit", "-qm", "Owner removed terminal work's specification")
    env.work.cancel(PRODUCT, 17, "accepted-cancel", "Cancelled after adoption")
    absent = service(env, planning).advance(PRODUCT, 17)
    assert absent.settled and absent.status == "already_clean" and absent.record.result_sha == git(env.s, "rev-parse", "planned")
    assert not planning.creations and not planning.sends


def test_engine_recovers_closed_work_and_acknowledges_only_settled_matching_role(tmp_path, monkeypatch):
    import asyncio
    from dataclasses import replace

    from auto_coder.automation_engine import AutomationEngine

    env = ProductScenario(tmp_path)
    env.work.cancel(PRODUCT, 17, "owner-cancel", "Owner withdrew the work")
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    engine = object.__new__(AutomationEngine)
    engine.github = planning
    cleanup = service(env, planning)
    monkeypatch.setattr("auto_coder.specification_work_state.WorkStateStore", lambda: WorkStateStore(env.work.path))
    monkeypatch.setattr("auto_coder.specification_cleanup.SpecificationCleanupService", lambda client: cleanup if client is planning else pytest.fail("Unexpected controller"))
    current = []
    acks = []
    monkeypatch.setattr(engine, "current_planning_pr_observations", lambda repo, purpose: tuple(current) if (repo, purpose) == (PRODUCT, "cancellation_cleanup") else pytest.fail("Wrong cleanup lane"))
    monkeypatch.setattr(engine, "acknowledge_planning_pr_observation", acks.append)
    planning.check = "failure"
    asyncio.run(engine._reconcile_terminal_specification_cleanup(PRODUCT))
    assert planning.creations == 1 and not acks and not planning.sends
    binding = WorkflowPrBindingRepository(SPEC).get_by_pr(planning.pr["number"]).binding
    planning.check = "success"
    seen = PlanningPrObserver(planning, PlanningPrObservationStore(PRODUCT)).observe(binding)
    current.extend((replace(seen, binding_id="unrelated-registered-role"), seen))
    asyncio.run(engine._reconcile_terminal_specification_cleanup(PRODUCT))
    assert acks == [seen] and len(planning.sends) == 1
    assert cleanup.store.by_work(PRODUCT, 17).settled


def test_interrupted_role_retirement_recovers_without_a_second_cleanup(tmp_path, monkeypatch):
    env = ProductScenario(tmp_path)
    env.work.cancel(PRODUCT, 17, "cancel", "Withdraw work")
    planning = TerminalPlanning(env)
    native_transport(planning, monkeypatch)
    with monkeypatch.context() as stopped:

        def unavailable(*args, **kwargs):
            raise OSError("Could not persist cleanup role retirement")

        stopped.setattr(WorkflowPrBindingRepository, "retire", unavailable)
        pending = service(env, planning).advance(PRODUCT, 17)
        assert pending.status == "unknown" and not pending.settled and pending.record.status == "merged"
        assert WorkflowPrBindingRepository(SPEC).get_by_pr(planning.pr["number"]).binding.state == "confirmed"
    restored = service(env, planning).advance(PRODUCT, 17)
    assert restored.settled and restored.record.result_sha == pending.record.result_sha
    assert WorkflowPrBindingRepository(SPEC).get_by_pr(planning.pr["number"]).binding.state == "superseded"
    assert planning.creations == len(planning.sends) == 1
