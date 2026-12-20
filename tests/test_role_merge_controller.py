"""Exercise the ordinary product sender and restart through native /merge and two real Git trees."""

from types import SimpleNamespace

import pytest

from auto_coder import pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine, _MergeOperationResumeHandler
from auto_coder.execution_trace import Outcome
from auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationIdentity, MergeOperationStore
from auto_coder.specification_product_merge import ProductMergePolicy
from auto_coder.specification_work_state import WorkConflict, WorkStateStore
from auto_coder.util.gh_cache import PullRequestMergeRoutes
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.pr_automation_fakes import install_pr_history
from tests.test_managed_implementation_contract import PAIR, PRODUCT, SPEC
from tests.test_specification_product_verification import ProductScenario, git

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class ProductController:
    def __init__(self, path, monkeypatch, *, env=None, changes=None):
        self.env = env if env is not None else ProductScenario(path)
        self.client = self.env.github
        self.contract = self.env.published(changes if changes is not None else {"docs/retention.md": "Product input retention is documented here."})
        self.head = self.client.pr["head"]["sha"]
        self.client.pr.update(user={"login": "implementation-author"})
        self.client.pr.setdefault("title", "Implement input retention")
        base = self.client.pr["base"]["sha"]
        commits = git(self.env.p, "rev-list", "--reverse", f"{base}..{self.head}").splitlines()
        self.client.pr["commits"] = len(commits)

        def messages(repository, number, head, count):
            assert (repository, number, head, count) == (PRODUCT, 31, self.head, len(commits))
            return tuple(git(self.env.p, "log", "-1", "--format=%B", revision) for revision in commits)

        self.client.get_pr_commit_messages_strict = messages
        self.identity = MergeOperationIdentity("https://api.github.com", PRODUCT, 31)
        self.store = MergeOperationStore(path / "native-operations.sqlite3")
        self.sends = []
        self.methods = []
        self.reject_squash = False
        self.inside_send = lambda: None
        self.on_routes = lambda: None
        self.hide_receipt = False
        self.config = AutomationConfig()
        self.config.MERGE_METHOD = "--squash"
        self.client.token = "product-fixture"
        self.client.get_pr_merge_routes_strict = self.routes
        self.client.get_pr_details = lambda result: result
        install_pr_history(self.client, lambda *_: self.client.pr["head"]["sha"])
        api = SimpleNamespace(pulls=SimpleNamespace(get=lambda *_: self.client.pr, merge=self.merge))
        monkeypatch.setattr("auto_coder.util.gh_cache.get_ghapi_client", lambda token: api)
        monkeypatch.setattr("auto_coder.merge_operation_adapter.get_ghapi_client", lambda token: api)
        monkeypatch.setattr("auto_coder.merge_operation_state.get_merge_operation_store", lambda: self.store)
        monkeypatch.setattr("auto_coder.specification_product_merge.product_merge_policy", lambda github, **kw: ProductMergePolicy(self.env.verifier(), self.store))
        monkeypatch.setattr(pr_processor, "_two_tier_gate_inputs", lambda *_: None)
        monkeypatch.setattr(pr_processor, "get_speculative_jules_lifecycle", lambda *a, **kw: None)
        monkeypatch.setattr(pr_processor, "_close_linked_issues", lambda *a: pytest.fail("Managed PR entered generic linked-Issue closure"))
        ctx, ordinary = self.env.reviewed(self.contract)
        self.verification = self.env.verifier().record_pr(self.contract, 31, ctx, ordinary)
        assert self.verification.status == "pass"

    def routes(self, repository, number):
        assert (repository, number) == (PRODUCT, 31)
        self.on_routes()
        return PullRequestMergeRoutes(PRODUCT, 31, self.client.pr["head"]["sha"], ((PRODUCT, 17),), False, False)

    def hold(self):
        work = WorkStateStore(self.env.work.path)
        roles = WorkflowPrBindingRepository(SPEC, self.env.path / "spec-roles.json")
        binding = roles.reserve(
            target_branch="planned", head_repository=SPEC, head_ref="amendment", purpose=WorkflowPrPurpose.SPECIFICATION, members=(17,), publication_attempt="formal-amendment", implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="planned"
        ).binding
        return work.register(binding, PAIR, {17: work.work(PRODUCT, 17).generation}).binding.binding_id

    def merge(self, owner, name, number, *, merge_method, sha):
        assert (f"{owner}/{name}", number, sha) == (PRODUCT, 31, self.head)
        self.sends.append(sha)
        self.methods.append(merge_method)
        if self.reject_squash and merge_method == "squash":
            from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubRequestContext, GitHubRequestError, GitHubRequestOutcome, GitHubResponseMetadata, RequestProvenance

            ctx = GitHubRequestContext("merge", "attempt", "controller", self.identity.api_origin, "PUT", "mutation", "/pulls/{number}/merge", PRODUCT)
            raise GitHubRequestError(GitHubRequestOutcome(ctx, 405, GitHubApiOutcome.REMOTE_ERROR, RequestProvenance.NETWORK, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, GitHubResponseMetadata(), 1, "Squash merge is disabled"))
        self.inside_send()
        destination = self.client.pr["base"]["ref"]
        git(self.env.p, "switch", "-q", destination)
        if merge_method == "squash":
            git(self.env.p, "merge", "--squash", sha)
            git(self.env.p, "commit", "-qm", "Integrate reviewed product change")
        else:
            assert merge_method == "merge"
            git(self.env.p, "merge", "--no-ff", "-qm", "Merge reviewed product change", sha)
        result = git(self.env.p, "rev-parse", destination)
        self.client.pr.update(state="closed", merged=True, merge_commit_sha=result)
        return {"merged": True} if self.hide_receipt else {"merged": True, "sha": result}

    def run(self):
        return pr_processor._merge_pr(PRODUCT, 31, {}, self.config, github_client=self.client, expected_head_sha=self.head)


def test_authorized_product_sender_revalidates_hold_at_wire_and_retries_after_withdrawal(tmp_path, monkeypatch):
    c = ProductController(tmp_path, monkeypatch)
    checks = []
    holds = []

    def before_final_claim():
        checks.append(1)
        if len(checks) == 2:
            holds.append(c.hold())

    c.on_routes = before_final_claim
    assert not c.run()
    assert len(holds) == 1 and c.sends == []
    work = WorkStateStore(c.env.work.path)
    assert work.work(PRODUCT, 17).hold == holds[0]
    assert work.withdraw(holds[0], "Owner rejected the amendment", rejected=True)
    assert c.run()
    assert c.sends == [c.head]
    assert work.work(PRODUCT, 17).terminal.result_sha == git(c.env.p, "rev-parse", "main")
    assert git(c.env.s, "rev-parse", "planned") == c.contract.adoption.commit


def test_lost_product_response_finishes_on_closed_pr_scheduler_without_a_second_merge(tmp_path, monkeypatch):
    c = ProductController(tmp_path, monkeypatch)
    work = WorkStateStore(c.env.work.path)

    def cancellation_races_with_native_merge():
        assert work.work(PRODUCT, 17).reservation
        with pytest.raises(WorkConflict):
            work.cancel(PRODUCT, 17, "cancel-at-wire", "Owner cancellation")
        with pytest.raises(WorkConflict):
            c.hold()

    c.inside_send = cancellation_races_with_native_merge
    c.hide_receipt = True
    assert not c.run()
    assert work.work(PRODUCT, 17).terminal is None
    operations = MergeOperationStore(tmp_path / "native-operations.sqlite3")
    retained = operations.get(c.identity)
    assert retained.effect(EffectName.MERGE).state is EffectState.DELIVERY_UNKNOWN
    engine = object.__new__(AutomationEngine)
    engine.github = c.client
    engine.config = AutomationConfig()
    monkeypatch.setattr(engine, "invalidations", SimpleNamespace(retire_ci_watches=lambda *_: None), raising=False)
    monkeypatch.setattr(engine, "_schedule_pr_owner_reclamation", lambda *_: None)
    monkeypatch.setattr(engine, "_get_implementation_slots", lambda *_: SimpleNamespace(reconcile=lambda *_: None))
    monkeypatch.setattr(engine, "notify_pr_merged_or_closed", lambda: None)
    engine._process_single_candidate = lambda *_a, **_kw: pytest.fail("Closed PR resumed into new work")
    first = c.client.pr.pop("merge_commit_sha")
    assert _MergeOperationResumeHandler(engine, PRODUCT)._run_impl(retained, 31) == Outcome.DEFERRED
    assert work.work(PRODUCT, 17).terminal is None
    c.client.pr["merge_commit_sha"] = first
    assert _MergeOperationResumeHandler(engine, PRODUCT)._run_impl(retained, 31) == Outcome.SUPERSEDED
    assert work.work(PRODUCT, 17).terminal.result_sha == first
    assert c.sends == [c.head]


@pytest.mark.parametrize("changed", ["none", "hold", "head", "ci"])
def test_alternate_method_acquires_fresh_work_authority_after_rejection(tmp_path, monkeypatch, changed):
    c = ProductController(tmp_path, monkeypatch)
    c.reject_squash = True

    def enabled_methods(repository):
        assert repository == PRODUCT
        assert c.env.work.work(PRODUCT, 17).reservation is None
        if changed == "hold":
            c.hold()
        elif changed == "head":
            (c.env.p / "extra.py").write_text("value = 2\n")
            git(c.env.p, "add", "extra.py")
            git(c.env.p, "commit", "-qm", "Revise implementation")
            c.client.pr["head"]["sha"] = git(c.env.p, "rev-parse", "HEAD")
        elif changed == "ci":
            c.client.conclusion = "failure"
        return ["--merge"]

    monkeypatch.setattr(pr_processor, "_get_allowed_merge_methods", enabled_methods)
    assert c.run() is (changed == "none")
    assert c.methods == (["squash", "merge"] if changed == "none" else ["squash"])
    assert (c.env.work.work(PRODUCT, 17).terminal is not None) is (changed == "none")
