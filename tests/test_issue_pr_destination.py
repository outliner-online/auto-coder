"""Apply an Issue target to actual local, cloud, review and durable merge boundaries."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from auto_coder.adversarial_validator import AdversarialValidationResult
from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine, _MergeOperationResumeHandler
from auto_coder.codex_observation import PullRequestEvidence, PullRequestPresence
from auto_coder.execution_trace import Outcome
from auto_coder.issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.issue_job_finalizer import publication_attempt_marker
from auto_coder.local_job_handoff import LocalJobStore
from auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationStore
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_codex_pr_recovery import poll, setup
from tests.test_github_app_reviewer import RecordingClient, auth_responses, configured_reviewer, response
from tests.test_issue_destination import Branches
from tests.test_issue_job_finalizer import _completed_job, _finalizer, _pr_snapshot
from tests.test_role_merge_controller import PAIR, PRODUCT, SPEC, ProductController, ProductScenario, git

pytestmark = pytest.mark.usefixtures("_use_real_commands")
TARGET = "release/R"


def bind(repository, issue):
    identity = IssueAttemptIdentity(*repository.split("/"), issue, "first")
    selected = IssueDispatchGuard().resolve_destination(identity, "Target-Branch: release/R", "main", Branches(), lambda: False)
    assert selected.explicit and selected.branch == TARGET


def test_recovered_local_create_requires_fresh_coordinates_without_replay(tmp_path):
    bind("owner/repo", 51)
    _, _, jobs, slots, completed = _completed_job(tmp_path, 51, destination=TARGET)
    attempts, reads = [], []
    candidate = _pr_snapshot(151, completed.work_branch, 51, base=TARGET)
    candidate["body"] += "\n" + publication_attempt_marker(completed.job_id)

    def create(*_):
        attempts.append(1)
        raise SystemExit("lost response")

    with pytest.raises(SystemExit):
        _finalizer(jobs, slots, lambda *_: None, create).finalize(completed.job_id)

    for destination in ("main", None, "foreign", "unavailable", TARGET):
        recovered = _finalizer(LocalJobStore(jobs.path), slots, lambda *_: candidate, create)

        def read(repo, number):
            reads.append((repo, number))
            if destination == "unavailable":
                raise TimeoutError
            observed = deepcopy(candidate)
            if destination == "foreign":
                observed["base"]["repo"]["full_name"] = "other/repo"
            else:
                observed["base"]["ref"] = destination
            return observed

        recovered._github.get_pull_request_metadata_strict = read
        result = recovered.finalize(completed.job_id)
        if destination != TARGET:
            assert result.disposition == "pending" and "destination" in result.diagnostic, result
            assert not slots.snapshot().owners[0].implementation_prs
            assert recovered._binding_store("owner/repo").get_by_pr(151).binding is None
        else:
            assert result.disposition == "published" and result.pr_number == 151, result
            assert slots.snapshot().owners[0].implementation_prs == (151,)
    assert attempts == [1]
    assert reads == [("owner/repo", 151)] * 5


@pytest.mark.parametrize("presence", [PullRequestPresence.PR_PRESENT, PullRequestPresence.PREVIOUSLY_PUBLISHED])
def test_cloud_open_and_closed_candidates_need_the_bound_destination(tmp_path, presence):
    bind("owner/repo", 1864)
    run, observations, wham, store, clock, queue, monitor = setup(tmp_path, destination=TARGET)
    observations.pr = PullRequestEvidence(presence, 151)
    reads = []
    state = "open" if presence is PullRequestPresence.PR_PRESENT else "closed"

    def read(repo, number):
        reads.append((repo, number))
        return dict(_pr_snapshot(151, run.publication_head_ref, 1864, base=branch), state=state)

    observations.github.get_pull_request_metadata_strict = read
    for branch in ("main", "", TARGET):
        poll(monitor)
        clock.value += 61
        if branch != TARGET:
            assert queue == [] and store.get(run.repo_name, run.task_id) is None
    assert store.get(run.repo_name, run.task_id).handoff_complete
    poll(monitor)
    assert queue == ([151] if state == "open" else [])
    assert reads == [("owner/repo", 151)] * 3
    assert wham.posts == []


@pytest.mark.parametrize("branch", ["main", None, TARGET])
def test_reviewer_app_rechecks_the_same_head_after_initial_confirmation(tmp_path, monkeypatch, branch):
    bind("owner/repo", 17)
    ledger = WorkflowPrBindingRepository("owner/repo")
    role = ledger.reserve(target_branch=TARGET, head_repository="owner/repo", head_ref="change", purpose=WorkflowPrPurpose.IMPLEMENTATION, members=(17,), publication_attempt="attempt", implementation_repository="owner/repo", specification_repository="owner/spec", specification_branch="spec")
    ledger.confirm(role.binding.binding_id, 42, repository="owner/repo", target_branch=TARGET, head_repository="owner/repo", head_ref="change")
    observed = dict(_pr_snapshot(42, "change", 17, base=TARGET), state="open", merged=False)
    observed["head"]["sha"] = "sha-a"
    replies = auth_responses()
    replies[2] = response(200, deepcopy(observed))
    observed["base"]["ref"] = branch
    replies.insert(-1, response(200, observed))
    client = RecordingClient(replies)
    outcome = configured_reviewer(tmp_path, client, monkeypatch).publish("owner/repo", 42, "sha-a", AdversarialValidationResult(result="PASS"))
    assert outcome.success is (branch == TARGET)
    assert outcome.definitely_not_sent is (branch != TARGET)
    assert len([call for call in client.calls if call[1].endswith("/pulls/42")]) == 2
    assert len([call for call in client.calls if call[1].endswith("/reviews")]) == int(branch == TARGET)


class TargetedProduct(ProductScenario):
    def reserve_product(self):
        assert PAIR.implementation.target_branch == "main"
        self.dispatch = IssueDispatchGuard()
        bind(PRODUCT, 17)
        git(self.p, "branch", TARGET, self.product_sha)
        self.github.pr["base"]["ref"] = TARGET
        original_api = self.github.api_for
        self.checked = []

        def check(owner, repo, branch):
            self.checked.append(branch)
            assert branch == TARGET
            return {"name": TARGET, "protected": False}

        def api(repo, **kwargs):
            result = original_api(repo, **kwargs)
            if repo == PRODUCT:
                result.repos.get_branch = check
            return result

        self.github.api_for = api
        return self.ledger.reserve(target_branch=TARGET, head_repository=PRODUCT, head_ref="product-17", purpose=WorkflowPrPurpose.IMPLEMENTATION, members=(17,), publication_attempt="product", implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="planned").binding

    def publish(self, role):
        return self.ledger.confirm(role.binding_id, 31, repository=PRODUCT, target_branch=TARGET, head_repository=PRODUCT, head_ref="product-17").binding


@pytest.mark.parametrize("fault", ["wrong-base", "outage", "binding", "missing-binding"])
def test_retarget_or_outage_between_capture_and_send_defers_then_recovers(tmp_path, monkeypatch, fault):
    c = ProductController(tmp_path, monkeypatch, env=TargetedProduct(tmp_path))
    routes = []
    original = c.client.get_pull_request_metadata_strict

    def change():
        routes.append(1)
        if len(routes) == 2:
            if fault == "wrong-base":
                c.client.pr["base"]["ref"] = "main"
            elif fault == "outage":
                c.client.get_pull_request_metadata_strict = lambda *_: (_ for _ in ()).throw(TimeoutError())
            else:
                faults.setattr(IssueDispatchGuard, "issue_destination", lambda *_: None if fault == "missing-binding" else (_ for _ in ()).throw(OSError()))

    with monkeypatch.context() as faults:
        c.on_routes = change
        assert not c.run()
        assert len(routes) == 2 and not c.sends
        assert not c.env.work.work(PRODUCT, 17).terminal
    c.client.get_pull_request_metadata_strict = original
    c.client.pr["base"]["ref"] = TARGET
    assert c.client.pr["head"]["sha"] == c.head
    c.store = MergeOperationStore(tmp_path / "native-operations.sqlite3")
    assert c.run()
    assert c.sends == [c.head] and c.methods == ["squash"]
    assert set(c.env.checked) == {TARGET}
    terminal = c.env.work.work(PRODUCT, 17).terminal
    assert terminal.result_sha == git(c.env.p, "rev-parse", TARGET) != c.head
    assert terminal.target.branch == TARGET


@pytest.mark.parametrize("wrong_destination", [False, True])
def test_scheduler_records_squash_receipt_but_settles_only_the_right_branch(tmp_path, monkeypatch, wrong_destination):
    c = ProductController(tmp_path, monkeypatch, env=TargetedProduct(tmp_path))
    if wrong_destination:
        c.inside_send = lambda: c.client.pr["base"].update(ref="main")
    c.hide_receipt = True
    assert not c.run()
    merged = c.client.pr["merge_commit_sha"]
    assert merged != c.head and c.sends == [c.head]
    actual = "main" if wrong_destination else TARGET
    assert git(c.env.p, "rev-parse", actual) == merged
    git(c.env.p, "commit", "--allow-empty", "-qm", "Later branch tip")
    c.client.pr["base"]["sha"] = git(c.env.p, "rev-parse", actual)
    c.store = MergeOperationStore(tmp_path / "native-operations.sqlite3")
    retained = c.store.get(c.identity)
    assert retained.effect(EffectName.MERGE).state is EffectState.DELIVERY_UNKNOWN
    engine = object.__new__(AutomationEngine)
    engine.github, engine.config = c.client, AutomationConfig()
    engine.invalidations = SimpleNamespace(retire_ci_watches=lambda *_: None)
    engine._schedule_pr_owner_reclamation = lambda *_: None
    engine._get_implementation_slots = lambda *_: SimpleNamespace(reconcile=lambda *_: None)
    engine.notify_pr_merged_or_closed = lambda: None
    engine._process_single_candidate = lambda *a, **kw: pytest.fail("Closed PR sent again")
    deliveries = []
    monkeypatch.setattr("auto_coder.managed_work_settlement.reconcile_managed_delivery", lambda _, decision: deliveries.append(decision))
    outcome = _MergeOperationResumeHandler(engine, PRODUCT)._run_impl(retained, 31)
    assert c.store.get(c.identity).effect(EffectName.MERGE).receipt.merge_commit_sha == merged
    work = WorkStateStore(c.env.work.path).work(PRODUCT, 17)
    if wrong_destination:
        assert outcome == Outcome.DEFERRED
        assert not deliveries and not work.terminal and work.reservation
        assert not c.run()
    else:
        assert outcome == Outcome.SUPERSEDED
        assert work.terminal.result_sha == merged and work.terminal.target.branch == TARGET
        assert deliveries == [work.terminal]
    assert c.sends == [c.head]


def test_auto_approval_and_reconstructed_scheduler_recheck_destination_after_review_lookup(tmp_path, monkeypatch):
    from auto_coder import merge_operation_adapter
    from auto_coder.automation_config import CandidateProcessingResult

    c = ProductController(tmp_path, monkeypatch, env=TargetedProduct(tmp_path))
    c.client.pr["user"]["login"] = "dependabot[bot]"
    reviewer = SimpleNamespace(login="reviewer[bot]", bot_login="reviewer[bot]", app_id=111, installation_id=222, token="review-token", repository=PRODUCT, api_origin=c.identity.api_origin)
    monkeypatch.setattr("auto_coder.pr_processor.resolve_reviewer_app_identity", lambda *_: reviewer)
    monkeypatch.setattr("auto_coder.pr_processor.resolve_reviewer_mutation_credential", lambda *_: reviewer)
    api = merge_operation_adapter.get_ghapi_client("product-fixture")
    approvals, observations = [], []

    def reviews(*args, **kw):
        observations.append(c.client.pr["base"]["ref"])
        if len(observations) <= 2:
            c.client.pr["base"]["ref"] = "main"
        return []

    def approve(owner, name, number, *, event, commit_id):
        approvals.append((f"{owner}/{name}", number, event, commit_id, c.client.pr["base"]["ref"]))
        return {"user": {"login": reviewer.login}, "id": 99, "state": "APPROVED", "commit_id": commit_id}

    api.pulls.list_reviews = reviews
    api.pulls.create_review = approve
    assert not c.run()
    assert observations == [TARGET] and not approvals and not c.sends

    def resume():
        c.store = MergeOperationStore(tmp_path / "native-operations.sqlite3")
        engine = object.__new__(AutomationEngine)
        engine.github, engine.config = c.client, c.config

        def enter_merge(repo, candidate, *, origin):
            assert (repo, candidate.data["number"], origin) == (PRODUCT, 31, "merge-operation-resumption")
            merged = c.run()
            return CandidateProcessingResult("pr", 31, success=merged, refill_retry_required=not merged)

        engine._process_single_candidate = enter_merge
        return _MergeOperationResumeHandler(engine, PRODUCT)._run_impl(c.store.get(c.identity), 31)

    assert resume() == Outcome.DEFERRED
    assert observations == [TARGET] and not approvals and not c.sends
    c.client.pr["base"]["ref"] = TARGET
    assert resume() == Outcome.DEFERRED
    assert observations == [TARGET, TARGET] and not approvals and not c.sends
    assert not c.env.work.work(PRODUCT, 17).terminal
    c.client.pr["base"]["ref"] = TARGET
    assert resume() == Outcome.COMPLETED
    assert approvals == [(PRODUCT, 31, "APPROVE", c.head, TARGET)]
    assert c.sends == [c.head]
    assert c.env.work.work(PRODUCT, 17).terminal.target.branch == TARGET


def test_explicit_default_keeps_its_guard_during_linked_issue_closure(monkeypatch):
    from unittest.mock import Mock

    from auto_coder.pr_processor import _close_linked_issues

    identity = IssueAttemptIdentity("owner", "repo", 17, "explicit-default")
    chosen = IssueDispatchGuard().resolve_destination(identity, "Target-Branch: main", "main", Branches(), lambda: False)
    assert chosen.explicit and chosen.branch == "main"
    ledger = WorkflowPrBindingRepository("owner/repo")
    reservation = ledger.reserve(target_branch="main", head_repository="owner/repo", head_ref="work", purpose=WorkflowPrPurpose.IMPLEMENTATION, members=(17,), publication_attempt="attempt", implementation_repository="owner/repo", specification_repository="owner/spec", specification_branch="spec")
    role = ledger.confirm(reservation.binding.binding_id, 42, repository="owner/repo", target_branch="main", head_repository="owner/repo", head_ref="work").binding
    assert role.explicit_destination
    candidate = dict(_pr_snapshot(42, "work", 17, base=TARGET), merged=True, merge_commit_sha="a" * 40)
    api = Mock()
    api.pulls.get.return_value = candidate
    client = SimpleNamespace(api_for=lambda *args, **kwargs: api)

    def close():
        _close_linked_issues("owner/repo", 42, client, confirmed_merge_commit_sha=candidate["merge_commit_sha"])

    close()
    assert not api.issues.method_calls
    candidate["base"]["ref"] = "main"
    with monkeypatch.context() as faults:
        faults.setattr(IssueDispatchGuard, "issue_destination", lambda *_: None)
        close()
        assert not api.issues.method_calls
    close()
    api.issues.update.assert_called_once_with("owner", "repo", 17, state="closed")
