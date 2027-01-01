"""Ordinary managed dispatch, real durable stores, and an isolated provider boundary."""

from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from auto_coder import issue_dispatch, issue_processor
from auto_coder.automation_config import AutomationConfig, Candidate, ExplicitTargetOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.cloud_run import CloudRunRepository
from auto_coder.codex_cloud_client import CodexSubmissionOutcome, CodexSubmissionResult
from auto_coder.codex_work_accounting import CodexWorkAccounting, CodexWorkPhase
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.github_request_governor import GitHubRequestDeferred
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_dispatch import DispatchOutcome, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.llm_backend_config import LLMBackendConfiguration, active_repo_context
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.util.github_request_outcome import GitHubRequestContext
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowBindingResult, WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_managed_implementation_contract import DOCUMENT, PAIR, PRODUCT, Scenario

pytestmark = [pytest.mark.usefixtures("_use_real_commands"), pytest.mark.real_specification_repository_admission]


@dataclass
class Provider:
    environment_id: str = "isolated-environment"
    calls: list[tuple[str, str]] = field(default_factory=list)
    lost: bool = False
    raises: bool = False
    typed_after_send: bool = False

    def submit_task(self, prompt, *, repo_name, base_branch, title):
        self.calls.append((repo_name, base_branch))
        assert "REQ-002: Record the late requirement completely." in prompt
        if self.typed_after_send:
            raise GitHubRequestDeferred(GitHubRequestContext("after-send", "read-attempt", "provider", "https://api.github.com", "GET", "read", "/issues/{number}", PRODUCT), "rate_limit_cooldown", 2000000120.0)
        if self.raises:
            raise OSError("response lost after submission")
        if self.lost:
            return CodexSubmissionResult(CodexSubmissionOutcome.INDETERMINATE, diagnostic="response lost after submission")
        return CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, task_id="task-isolated", task_url="https://example.invalid/task-isolated")


class DispatchScenario:
    def __init__(self, tmp_path, monkeypatch, scenario=Scenario):
        self.env = scenario(tmp_path, runtime=True)
        self.clock = 2000000000.0
        self.deadline = self.clock + 120
        self.site = ""
        self.failure = "typed"
        self.before_refusal = lambda: None
        self.provider = Provider()
        self.identity = IssueAttemptIdentity(*PRODUCT.split("/"), 17, "0")
        self.slots = ImplementationSlotRepository(PRODUCT, 2)
        self.owner = ImplementationOwner("issue", 17)
        self.config = AutomationConfig()
        SpecificationPairStore().bind(17, "0", PAIR)
        self.env.github.get_repository = lambda repository: {"full_name": repository, "id": PAIR.implementation.repository_id}
        self.env.github.get_item_type_strict = lambda *_: "issue"
        self.env.github.get_issue = lambda _repo, number: dict(self.env.github.family.issues[number])
        self.env.github.get_issue_details = lambda issue: dict(issue)
        self.env.github.get_open_pull_requests = lambda *_: []
        self.env.github.get_connected_prs = lambda *_a, **_k: []
        monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_weekly_usage", lambda **_: None)
        self.comments = []
        self.env.github.add_comment_to_issue = lambda *args: self.comments.append(args)
        self.env.github.get_issue_comments = lambda *_: [{"body": args[2]} for args in self.comments]
        monkeypatch.setattr("auto_coder.util.gh_cache.GitHubClient.get_instance", lambda **_: self.env.github)
        configuration = LLMBackendConfiguration.load_from_dict({"backend": {"order": ["codex-cloud"]}, "backends": {"codex-cloud": {"backend_type": "codex-cloud"}}})
        self.configuration = configuration
        monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: configuration)
        monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient", lambda **_: self.provider)
        monkeypatch.setattr(issue_dispatch, "time", SimpleNamespace(time=lambda: self.clock))
        strict = self.env.github.family.get_issue_dispatch_snapshot_strict

        def issue_read(*args, **kwargs):
            if self.site == self.phase:
                self.before_refusal()
                refusal = GitHubRequestDeferred(GitHubRequestContext("contract-read", "read-attempt", "contract", "https://api.github.com", "GET", "read", "/issues/{number}", PRODUCT), "rate_limit_cooldown", self.deadline)
                if self.failure == "string":
                    raise RuntimeError(str(refusal))
                raise refusal
            return strict(*args, **kwargs)

        monkeypatch.setattr(self.env.github.family, "get_issue_dispatch_snapshot_strict", issue_read)
        revalidate = issue_processor.revalidate_issue_provider

        def provider_read(*args, **kwargs):
            self.phase = "provider-entry" if self.checks == 0 else "fenced-revalidation"
            self.checks += 1
            try:
                return revalidate(*args, **kwargs)
            finally:
                self.phase = "ordinary-admission"

        monkeypatch.setattr(issue_processor, "revalidate_issue_provider", provider_read)

    def dispatch(self, retry_authority=None):
        self.slots = ImplementationSlotRepository(PRODUCT, 2)
        self.checks = 0
        self.phase = "ordinary-admission"
        # Every pass constructs new guards, journals and role stores in production.
        with get_trace_collector().start_execution(PRODUCT, "issue", 17, origin="worker") as execution:
            self.execution_id = execution.scope.execution_id
            return issue_processor._dispatch_issue_candidates(PRODUCT, {"number": 17, "title": "Synthetic managed issue", "labels": []}, self.config, self.env.github, ["codex-cloud"], implementation_slots=self.slots, retry_authority=retry_authority)

    def retained(self):
        return IssueDispatchGuard().inspect(self.identity, import_legacy=False)

    def operations(self):
        incarnation = self.slots.owner_incarnation(self.owner)
        return CodexWorkAccounting(self.slots).snapshot(self.owner, incarnation).operations

    def engine_dispatch(self, **options):
        self.checks = 0
        self.phase = "ordinary-admission"
        self.slots = ImplementationSlotRepository(PRODUCT, 2)
        engine = AutomationEngine(self.env.github, self.config)
        self.engine = engine
        engine.local_job_store = getattr(self, "jobs", None)
        engine.implementation_slots = self.slots
        self.routing = engine.issue_stage_routing
        # The direct replay enters below AutomationEngine._worker_loop.
        with active_repo_context(PRODUCT), get_trace_collector().start_execution(PRODUCT, "issue", 17, origin="worker") as execution:
            self.execution_id = execution.scope.execution_id
            return engine._process_single_candidate_unified(PRODUCT, Candidate("issue", dict(self.env.github.family.issues[17]), 0), self.config, origin="worker", **options)


@pytest.mark.parametrize("site", ["provider-entry", "fenced-revalidation"])
def test_normal_engine_reopens_semantic_ownership_after_unsent_read(tmp_path, monkeypatch, site):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.site = site
    first = s.engine_dispatch()
    assert first.dispatch_result is not None, first
    assert first.dispatch_result.outcome is DispatchOutcome.DEFERRED, first
    assert first.cloud_submission_not_started is True
    assert first.retry_not_before == s.deadline
    assert s.provider.calls == []
    generation = s.slots.implementation_generation(s.owner)
    assert s.routing.is_implementation_owned(PRODUCT, 17, generation)
    assert s.routing.implementation_not_started(PRODUCT, 17, generation)
    if site == "fenced-revalidation":
        assert s.operations()[0].phase is CodexWorkPhase.SETTLED
    s.site, s.clock = "", s.deadline - 1
    early = s.engine_dispatch()
    assert early.dispatch_result is not None, early
    assert early.dispatch_result.read_deferral == first.dispatch_result.read_deferral
    assert s.provider.calls == []
    assert s.routing.implementation_not_started(PRODUCT, 17, generation)
    s.clock = s.deadline
    final = s.engine_dispatch()
    assert final.dispatch_result is not None, final
    assert final.dispatch_result.outcome is DispatchOutcome.REMOTE_ACCEPTED, final
    assert s.provider.calls == [(PRODUCT, "main")]
    assert not s.routing.implementation_not_started(PRODUCT, 17, generation)
    assert s.engine_dispatch().dispatch_result.provider_reference == final.dispatch_result.provider_reference
    assert s.provider.calls == [(PRODUCT, "main")]


@pytest.mark.parametrize("failure", ["lost-response", "provider-entry", "fenced-revalidation"])
def test_normal_engine_never_reopens_unknown_delivery(tmp_path, monkeypatch, failure):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.provider.lost = failure == "lost-response"
    if not s.provider.lost:
        s.site, s.failure = failure, "string"
    first = s.engine_dispatch()
    assert first.dispatch_result.outcome is DispatchOutcome.INDETERMINATE
    assert first.cloud_submission_not_started is False
    generation = s.slots.implementation_generation(s.owner)
    assert not s.routing.implementation_not_started(PRODUCT, 17, generation)
    expected_calls = [(PRODUCT, "main")] if s.provider.lost else []
    s.site, s.clock = "", s.deadline + 1
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.SKIPPED
    assert s.provider.calls == expected_calls
    assert s.retained().outcome is DispatchOutcome.INDETERMINATE


def test_normal_reentry_rechecks_provider_admission_and_active_execution(tmp_path, monkeypatch):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.site = "fenced-revalidation"
    first = s.engine_dispatch()
    assert first.dispatch_result.read_deferral is not None
    generation = s.slots.implementation_generation(s.owner)
    s.site, s.clock = "", s.deadline
    execution = s.slots.start_execution(s.owner, generation=generation)
    assert execution is not None
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.DEFERRED
    assert s.provider.calls == []
    assert s.retained().read_deferral == first.dispatch_result.read_deferral
    s.slots.finish_execution(s.owner, execution)
    s.configuration.backends["codex-cloud"].enabled = False
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.DEFERRED
    assert s.provider.calls == []
    assert s.retained().read_deferral == first.dispatch_result.read_deferral
    s.configuration.backends["codex-cloud"].enabled = True
    final = s.engine_dispatch()
    assert final.dispatch_result.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert s.provider.calls == [(PRODUCT, "main")]
    assert not s.routing.implementation_not_started(PRODUCT, 17, generation)
    assert s.engine_dispatch().dispatch_result.provider_reference == final.dispatch_result.provider_reference
    assert s.provider.calls == [(PRODUCT, "main")]


@pytest.mark.parametrize("site", ["provider-entry", "fenced-revalidation"])
def test_typed_read_wait_reopens_then_sends_once_through_ordinary_admission(tmp_path, monkeypatch, site):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.site = site
    first = s.dispatch().result
    retained = s.retained()
    assert first.outcome is retained.outcome is DispatchOutcome.DEFERRED
    assert retained.read_deferral == first.read_deferral
    assert (retained.read_deferral.adoption_id, retained.read_deferral.attempt, retained.read_deferral.incarnation, retained.read_deferral.phase, retained.read_deferral.retry_at) == (s.env.adoption.adoption_id, "0", first.claim_incarnation, site, s.deadline)
    assert s.provider.calls == s.comments == []
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == []
    if site == "fenced-revalidation":
        (operation,) = s.operations()
        assert operation.phase is CodexWorkPhase.SETTLED
        assert operation.definite_non_delivery and not operation.accepted
        assert WorkflowPrBindingRepository(PRODUCT).get_active(17, WorkflowPrPurpose.IMPLEMENTATION).disposition is WorkflowBindingDisposition.NOT_FOUND
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    (event,) = [event for event in events if event.execution_id == s.execution_id and event.stage_id == "issue.dispatch.codex-cloud"]
    assert event.outcome == Outcome.DEFERRED.value
    assert event.facts["phase"] == site and event.facts["retry_at"] == s.deadline
    s.site = ""
    s.clock = s.deadline - 0.01
    assert s.dispatch().result.read_deferral == retained.read_deferral
    assert s.checks == 0 and s.provider.calls == []
    s.clock = s.deadline
    sent = s.dispatch().result
    assert sent.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert sent.identity == first.identity and sent.claim_incarnation != first.claim_incarnation
    assert s.provider.calls == [(PRODUCT, "main")]
    run = CloudRunRepository(PRODUCT).get(17, 0)
    assert (run.attempt, run.adoption_id, run.implementation_incarnation, run.submission_outcome) == (0, s.env.adoption.adoption_id, sent.claim_incarnation, "accepted")
    assert s.dispatch().result.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert s.provider.calls == [(PRODUCT, "main")]


@pytest.mark.parametrize("response", ["unknown", "exception", "typed-after-send"])
def test_lost_response_and_missing_journal_never_authorize_replacement(tmp_path, monkeypatch, response):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.provider.lost = True
    s.provider.raises = response == "exception"
    s.provider.typed_after_send = response == "typed-after-send"
    assert s.dispatch().result.outcome is DispatchOutcome.INDETERMINATE
    assert CloudRunRepository(PRODUCT).get(17, 0).submission_outcome == "indeterminate"
    assert s.retained().read_deferral is None
    s.provider.lost = False
    assert s.dispatch().result.outcome is DispatchOutcome.INDETERMINATE
    assert s.provider.calls == [(PRODUCT, "main")]


@pytest.mark.parametrize("site", ["provider-entry", "fenced-revalidation"])
def test_presentation_text_and_missing_receipt_do_not_prove_non_submission(tmp_path, monkeypatch, site):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.site, s.failure = site, "string"
    assert s.dispatch().result.outcome is DispatchOutcome.INDETERMINATE
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == []
    assert s.retained().read_deferral is None
    s.site, s.clock = "", s.deadline + 1
    assert s.dispatch().result.outcome is DispatchOutcome.INDETERMINATE
    assert s.provider.calls == []


@pytest.mark.parametrize("failure", ["accounting-write", "publication-write", "dispatch-write", "stale-slot", "stale-dispatch", "published-role"])
def test_unsettleable_execution_stays_suppressing(tmp_path, monkeypatch, failure):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.site = "fenced-revalidation"
    other = ImplementationOwner("issue", 19)
    assert s.slots.reserve(other)
    other_before = next(item for item in s.slots.snapshot().owners if item.owner == other)
    original_retire = WorkflowPrBindingRepository.retire

    def refuse_retire(self, *args, **kwargs):
        if self.repository == PRODUCT:
            return WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE, diagnostic="isolated failed write")
        return original_retire(self, *args, **kwargs)

    def break_settlement():
        if failure == "accounting-write":
            monkeypatch.setattr(s.slots, "_write", lambda *_: (_ for _ in ()).throw(OSError("isolated write failure")))
        elif failure == "publication-write":
            monkeypatch.setattr(WorkflowPrBindingRepository, "retire", refuse_retire)
        elif failure == "dispatch-write":
            with IssueDispatchGuard()._connect() as db:
                db.execute("CREATE TRIGGER refuse_deferral BEFORE INSERT ON issue_dispatch_read_deferrals BEGIN SELECT RAISE(FAIL, 'isolated dispatch write failure'); END")
        elif failure == "published-role":
            ledger = WorkflowPrBindingRepository(PRODUCT)
            role = ledger.get_active(17, WorkflowPrPurpose.IMPLEMENTATION).binding
            assert ledger.confirm(role.binding_id, 31, repository=PRODUCT, target_branch="main", head_repository=PRODUCT, head_ref=role.head_ref).disposition is WorkflowBindingDisposition.CONFIRMED
        elif failure == "stale-slot":
            # Simulate a concurrent owner replacement at the durable boundary.
            with s.slots._state_lock():
                owners = s.slots._read()
                owners[s.owner.key]["incarnation"] = "another-owner"
                s.slots._write(owners)
        else:
            with IssueDispatchGuard()._connect() as db:
                db.execute("UPDATE issue_dispatch_handoffs SET incarnation='another-execution' WHERE issue_number=17")

    s.before_refusal = break_settlement
    first = s.dispatch().result
    assert first.outcome is (DispatchOutcome.DEFERRED if failure in {"stale-dispatch", "dispatch-write"} else DispatchOutcome.INDETERMINATE)
    assert s.retained().read_deferral is None
    if failure == "stale-dispatch":
        assert s.retained().claim_incarnation == "another-execution"
    s.site, s.clock = "", s.deadline + 1
    assert s.dispatch().result.outcome is (DispatchOutcome.DEFERRED if failure == "stale-dispatch" else DispatchOutcome.INDETERMINATE)
    assert s.provider.calls == []
    assert next(item for item in s.slots.snapshot().owners if item.owner == other) == other_before
    if failure == "published-role":
        retained_role = WorkflowPrBindingRepository(PRODUCT).get_active(17, WorkflowPrPurpose.IMPLEMENTATION).binding
        assert (retained_role.state, retained_role.pr_number) == ("confirmed", 31)


def test_adopted_revision_change_during_wait_cannot_retarget_the_attempt(tmp_path, monkeypatch):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.site = "fenced-revalidation"
    first = s.engine_dispatch().dispatch_result
    s.env.artifact(DOCUMENT.replace("Retain the accepted input.", "Retain a different input."))
    s.env.adopt("replacement", 71)
    s.site, s.clock = "", s.deadline + 1
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.DEFERRED
    assert s.retained().read_deferral == first.read_deferral
    assert s.provider.calls == []


def _local_attempt(tmp_path, monkeypatch, fault="", *, backend="codex"):
    from auto_coder.local_job_handoff import LocalJobStore
    from tests.test_specification_product_verification import ProductScenario

    s = DispatchScenario(tmp_path, monkeypatch, ProductScenario)
    s.jobs = LocalJobStore()
    config = LLMBackendConfiguration.load_from_dict({"backend": {"order": [backend]}, "backends": {backend: {"backend_type": backend}}})
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", lambda **_: None)
    options = dict(explicit_only=True, force=True, retry=True, retry_request_id="original-retry") if fault == "explicit" else {}
    first = s.engine_dispatch(**options)
    assert first.dispatch_result and first.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, first
    return _finish_attempt(s, first.dispatch_result.provider_reference, tmp_path, fault)


def _finish_attempt(s, job_id, tmp_path, fault=""):
    from auto_coder.local_job_handoff import InvocationOutcome

    claim = s.jobs.claim(job_id, "fixture-runner")
    assert claim.acquired
    assert s.jobs.bind_workspace(
        claim,
        workspace_path=tmp_path,
        source_commit=s.env.product_sha,
        source_ref="refs/remotes/origin/other" if fault == "source" else "refs/remotes/origin/main",
        work_branch="issue-17",
        publication_remote="origin",
        owner_incarnation=s.slots.owner_incarnation(s.owner),
        owner_generation=s.slots.implementation_generation(s.owner),
    )
    assert s.jobs.mark_provider_entered(claim)
    if fault == "running":
        return s
    outcome = InvocationOutcome.CANNOT_FIX
    artifact = s.jobs.persist_result_artifact(claim, outcome, "CANNOT_FIX")
    assert s.jobs.record_result(claim, outcome, artifact.artifact_id)
    assert s.jobs.mark_downstream_pending(claim)
    if fault == "publication":
        assert s.jobs.record_effect(claim, "pr_dispatch", "indeterminate", "response lost")
    assert s.jobs.settle(claim, "cannot_fix")
    s.slots.finish_execution(s.owner, claim.record.implementation_execution_id)
    return s


def _replace(s):
    s.env.artifact(DOCUMENT.replace("late requirement", "amended requirement"))
    s.env.adopt("replacement", 72)


def test_ordinary_amendment(tmp_path, monkeypatch):
    from auto_coder.issue_local_job import IssueJobAuthorizationPorts, IssueLocalJobAdapter
    from auto_coder.local_job_handoff import LocalJobStore
    from auto_coder.managed_family_admission import managed_family_gate

    s = _local_attempt(tmp_path, monkeypatch)
    (old,) = s.jobs.issue_job_evidence(PRODUCT, 17)
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.SKIPPED
    assert not s.routing.retry_requests(PRODUCT, 17)
    _replace(s)
    second = s.engine_dispatch()
    assert second.dispatch_result and second.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, second
    assert second.dispatch_result.provider_reference != old.job.job_id
    (retry,) = s.routing.retry_requests(PRODUCT, 17)
    assert retry.status == "owned"
    assert retry.ownership_reference != old.job.implementation_execution_id
    assert retry.attempt_id != old.job.upstream_attempt
    assert s.slots.retry_acquisition_reference(s.owner, retry.request_id, retry.attempt_id, retry.generation) == retry.ownership_reference
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    (event,) = [event for event in events if event.execution_id == s.execution_id and event.stage_id == "issue.specification-successor"]
    assert event.outcome == Outcome.COMPLETED.value and event.facts["attempt_id"] == retry.attempt_id
    from unittest.mock import patch

    from tests.test_dashboard_observability import _mounted_detail

    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 17, PRODUCT)
    assert "replacement specification admitted" in diagram
    assert "manual retry authorized" not in diagram
    s.jobs = LocalJobStore()
    job = s.jobs.get(second.dispatch_result.provider_reference)
    assert (job.upstream_attempt, job.implementation_execution_id, job.adopted_specification_id, job.cloud_predecessor) == (retry.attempt_id, retry.ownership_reference, s.env.adoption.adoption_id, "")
    assert f"{s.env.commit}/changes/17.md" in job.invocation_input and "amended requirement" in job.invocation_input
    for record in (old.job, job):
        assert s.env.work.implementation_attempt_adoption(PRODUCT, 17, "slot-execution", record.implementation_execution_id) == record.adopted_specification_id
        assert s.env.work.implementation_attempt_adoption(PRODUCT, 17, record.upstream_attempt, record.upstream_incarnation) == record.adopted_specification_id
    ports = IssueJobAuthorizationPorts(s.env.github, "main", lambda _: True, lambda repo, issue, snapshot: snapshot, lambda repo, snapshot, _: managed_family_gate(s.env.github, repo, 17, work=s.env.work).generation)
    adapter = IssueLocalJobAdapter(ports, PRODUCT, s.jobs, s.slots, s.env.p)
    assert not adapter.authorize_provider_entry(old.job)
    entries = []
    for _ in range(2):
        claim = s.jobs.claim(job.job_id, "new-runner")
        if claim.acquired and adapter.authorize_provider_entry(claim.record) and s.jobs.mark_provider_entered(claim):
            entries.append(claim.record.job_id)
        assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.SKIPPED
    assert entries == [job.job_id]
    assert s.routing.retry_requests(PRODUCT, 17) == (retry,)
    prior, current = s.jobs.issue_job_evidence(PRODUCT, 17)
    assert prior == old and current.job.job_id == job.job_id and current.job.provider_entered
    assert s.jobs.get_result_artifact(old.job.result_reference).output == "CANNOT_FIX"
    assert s.provider.calls == []

    s.env.ledger = WorkflowPrBindingRepository(PRODUCT)

    def reserve_current():
        return s.env.ledger.reserve(
            target_branch="main", head_repository=PRODUCT, head_ref="product-17", purpose=WorkflowPrPurpose.IMPLEMENTATION, members=(17,), publication_attempt=job.job_id, implementation_repository=PRODUCT, specification_repository=PAIR.specification.canonical_name, specification_branch="planned"
        ).binding

    monkeypatch.setattr(s.env, "reserve_product", reserve_current)
    contract = s.env.published({"README.md": "Document the change.\n"})
    duplicate = s.engine_dispatch()
    assert duplicate.target_outcome is ExplicitTargetOutcome.SKIPPED, duplicate
    assert s.jobs.issue_job_evidence(PRODUCT, 17) == (prior, current)
    assert s.routing.retry_requests(PRODUCT, 17) == (retry,) and s.provider.calls == []
    assert contract.adoption.adoption_id == job.adopted_specification_id
    ctx, review = s.env.reviewed(contract)
    verifier = s.env.verifier()
    assert verifier.ordinary_verdict(contract, 31, ctx.product_head_sha, ctx.product_base_sha) is None
    accepted = verifier.record_pr(contract, 31, ctx, review)
    assert accepted.status == "pass", accepted.reason
    monkeypatch.setattr("auto_coder.pr_processor._two_tier_gate_inputs", lambda *_: None)
    assert verifier.current_pass(accepted.verification_id)
    s.env.github.conclusion = "failure"
    assert verifier.current_pass(accepted.verification_id) is None
    s.env.github.conclusion = "success"
    s.env.github.request_changes = True
    assert verifier.current_pass(accepted.verification_id) is None


@pytest.mark.parametrize("fault", ["running", "publication", "changed", "manual-running", "pending", "role", "slot", "stale-retry", "unknown-retry", "source"])
def test_amendment_refuses_unresolved_ownership(tmp_path, monkeypatch, fault):
    s = _local_attempt(tmp_path, monkeypatch, fault.removeprefix("manual-"))
    before = s.jobs.issue_job_evidence(PRODUCT, 17)
    _replace(s)
    if fault == "unknown-retry":
        s.routing.accept_retry_request("missing-handoff", PRODUCT, 17, before[0].job.owner_generation)
        s.routing.mark_retry_owned("missing-handoff", "unknown-execution")
    if fault == "role":
        s.env.ledger = WorkflowPrBindingRepository(PRODUCT)
        assert s.env.reserve_product()
    if fault == "stale-retry":
        s.routing.accept_retry_request("replayed", PRODUCT, 17, before[0].job.owner_generation)
    if fault == "pending":
        s.routing.accept_retry_request("other", PRODUCT, 17, before[0].job.owner_generation)
    if fault in {"changed", "slot"}:
        start = ImplementationSlotRepository.start_execution

        def change_during_start(slots, *args, **kwargs):
            if fault == "slot":
                assert slots.record_provider_session(s.owner, "competing")
            else:
                s.env.artifact(DOCUMENT.replace("late requirement", "third requirement"))
                s.env.adopt("third", 73)
            return start(slots, *args, **kwargs)

        monkeypatch.setattr(ImplementationSlotRepository, "start_execution", change_during_start)
    options = dict(explicit_only=True, force=True, retry=True) if fault.startswith("manual") else {}
    if fault == "stale-retry":
        options = dict(explicit_only=True, force=True, retry=True, retry_request_id="replayed")
    result = s.engine_dispatch(**options)
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED, result
    assert s.jobs.issue_job_evidence(PRODUCT, 17) == before
    assert len(IssueDispatchGuard().local_issue_handoffs(PRODUCT, 17)) == 1
    assert s.provider.calls == []
    assert s.slots.implementation_generation(s.owner) == before[0].job.owner_generation
    if fault == "changed":
        assert s.routing.retry_requests(PRODUCT, 17)[0].status == "invalidated"
    if fault not in {"changed", "pending", "slot", "stale-retry", "unknown-retry"}:
        assert not s.routing.retry_requests(PRODUCT, 17)


def test_overlapping_amendment_after_restart(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from copy import copy

    from auto_coder.local_job_handoff import LocalJobStore
    from auto_coder.managed_family_admission import managed_family_gate

    s = _local_attempt(tmp_path, monkeypatch)
    _replace(s)
    generation = managed_family_gate(s.env.github, PRODUCT, 17).generation
    # A pre-upgrade wake acquired a slot, then deferred before sending.
    execution = s.slots.start_execution(s.owner, generation=generation)
    assert execution
    s.env.work.pin_implementation_attempt(s.env.adoption, "slot-execution", execution)
    s.routing.record_implementation_owned(PRODUCT, 17, generation)
    s.slots.finish_execution(s.owner, execution)
    s.routing.record_implementation_not_started(PRODUCT, 17, generation, "pre-dispatch refusal")
    workers = [copy(s), copy(s)]
    for worker in workers:
        worker.jobs = LocalJobStore()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda worker: worker.engine_dispatch(), workers))
    assert sum(bool(result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED) for result in results) == 1, results
    (authority,) = s.routing.retry_requests(PRODUCT, 17)
    assert authority.status == "owned" and authority.ownership_reference != execution
    assert s.slots.active_execution_ids(s.owner) == (authority.ownership_reference,)
    _, new = s.jobs.issue_job_evidence(PRODUCT, 17)
    assert new.job.upstream_attempt == authority.attempt_id
    assert s.provider.calls == []


def test_amendment_after_owned_explicit_attempt(tmp_path, monkeypatch):
    s = _local_attempt(tmp_path, monkeypatch, "explicit")
    (prior,) = s.routing.retry_requests(PRODUCT, 17)
    (old,) = s.jobs.issue_job_evidence(PRODUCT, 17)
    assert (prior.status, prior.attempt_id, prior.ownership_reference) == ("owned", old.job.upstream_attempt, old.job.implementation_execution_id)
    _replace(s)
    replay = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id=prior.request_id)
    assert replay.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert s.routing.retry_requests(PRODUCT, 17) == (prior,)
    assert s.jobs.issue_job_evidence(PRODUCT, 17) == (old,)
    result = s.engine_dispatch()
    assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, result
    original, successor = s.routing.retry_requests(PRODUCT, 17)
    assert original == prior and successor.attempt_id != prior.attempt_id
    assert s.jobs.get(result.dispatch_result.provider_reference).upstream_attempt == successor.attempt_id
    _finish_attempt(s, result.dispatch_result.provider_reference, tmp_path)
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.SKIPPED
    manual = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="current-retry")
    assert manual.dispatch_result and manual.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, manual
    latest = s.routing.retry_request("current-retry")
    assert latest.generation == successor.generation and latest.attempt_id != successor.attempt_id
    assert s.jobs.get(manual.dispatch_result.provider_reference).upstream_attempt == latest.attempt_id


@pytest.mark.parametrize("case", ["retry", "replace", "capacity", "uncertain", "live"])
def test_successor_restart_before_handoff(tmp_path, monkeypatch, case):
    from auto_coder.local_job_handoff import LocalJobStore
    from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

    s = _local_attempt(tmp_path, monkeypatch)
    _replace(s)
    if case in ("retry", "replace"):

        def refuse(*args, **kwargs):
            raise ManagedContractUnavailable("temporary pre-dispatch refusal")

        with monkeypatch.context() as fault:
            fault.setattr(ManagedImplementationContracts, "admit_execution", refuse)
            first = s.engine_dispatch()
        assert first.cloud_submission_not_started is True
        (prior,) = s.routing.retry_requests(PRODUCT, 17)
        assert prior.confirmed_unstarted and s.routing.implementation_not_started(PRODUCT, 17, prior.generation)
    else:
        assert s.slots.release_unbound_idle_owner(s.owner)
        occupied = [ImplementationOwner("issue", n) for n in (21, 22)]
        for owner in occupied:
            assert s.slots.start_execution(owner, generation="other")
        first = s.engine_dispatch()
        assert first.capacity_deferred, first
        (prior,) = s.routing.retry_requests(PRODUCT, 17)
        assert prior.status == "pending" and not prior.ownership_reference and prior.refusal
        for owner in occupied:
            s.slots.finish_execution(owner, s.slots.active_execution_ids(owner)[0], release_unused_reservation=True)
            s.slots.release_unbound_idle_owner(owner)
        if case == "uncertain":
            s.routing.defer_retry_acquisition(prior.request_id, "unknown result")
        if case == "live":
            assert s.slots.start_execution(s.owner, generation=prior.generation, retry_request_id=prior.request_id, implementation_attempt_id=prior.attempt_id)
    if case != "retry":
        s.env.artifact(DOCUMENT.replace("late requirement", "third requirement"))
        s.env.adopt("third", 73)
    s.jobs = LocalJobStore()
    assert len(s.jobs.issue_job_evidence(PRODUCT, 17)) == 1
    second = s.engine_dispatch()
    if case in ("live", "uncertain"):
        assert second.target_outcome is ExplicitTargetOutcome.DEFERRED, second
        assert len(s.jobs.issue_job_evidence(PRODUCT, 17)) == 1
        assert s.routing.retry_request(prior.request_id).status == "pending"
        return
    assert second.dispatch_result and second.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, second
    old, new = s.routing.retry_requests(PRODUCT, 17)
    assert old.status == ("invalidated" if case == "capacity" else "owned")
    assert new.status == "owned" and new.attempt_id != old.attempt_id
    assert s.jobs.get(second.dispatch_result.provider_reference).adopted_specification_id == s.env.adoption.adoption_id
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.SKIPPED
    assert len(s.jobs.issue_job_evidence(PRODUCT, 17)) == 2
    assert s.provider.calls == []


@pytest.mark.parametrize("case", ["supported", "disabled", "retired", "unknown", "missing", "unconfigured"])
def test_difficult_configured_pool(tmp_path, monkeypatch, case):
    from unittest.mock import patch

    from auto_coder.local_job_handoff import LocalJobStore
    from tests.test_specification_product_verification import ProductScenario

    s = DispatchScenario(tmp_path, monkeypatch, ProductScenario)
    s.jobs = LocalJobStore()
    s.env.github.family.issues[17]["labels"] = ["difficult"]
    backends = {
        "ordinary": {"backend_type": "qwen"},
        "first": {"backend_type": "qwen", "enabled": case != "disabled"},
        "second": {"backend_type": "auggie"},
        "retired": {"backend_type": "jules"},
        "unknown": {"backend_type": "unsupported"},
    }
    order = {"supported": ["retired", "first", "second"], "disabled": ["first"], "unconfigured": []}.get(case, [case])
    config = LLMBackendConfiguration.load_from_dict({"backend": {"order": ["ordinary"]}, "backend_with_high_score_cloud": {"order": order} if order else {}, "backends": backends})
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: config)
    with (
        patch("auto_coder.cli_helpers.build_backend_manager") as build,
        patch("auto_coder.cli_helpers.create_high_score_backend_manager") as fallback,
        patch.object(issue_processor, "_take_issue_actions", return_value=["existing fallback"]) as inline,
    ):
        result = s.engine_dispatch()
    if case == "unconfigured":
        fallback.assert_called_once_with()
        inline.assert_called_once()
        assert inline.call_args.kwargs["backend_manager"] is fallback.return_value
        assert inline.call_args.kwargs["managed_contract"].adoption.adoption_id == s.env.adoption.adoption_id
        assert result.actions == ["existing fallback"] and not s.jobs.issue_job_evidence(PRODUCT, 17)
        return
    fallback.assert_not_called()
    inline.assert_not_called()
    assert s.provider.calls == []
    if case == "supported":
        receipt = result.dispatch_result
        assert receipt and receipt.outcome is DispatchOutcome.LOCAL_ACCEPTED, result
        assert (receipt.backend_name, receipt.provider) == ("first", "qwen")
        assert build.call_count == 1 and build.call_args.kwargs["selected_backends"] == ["first"]
        (evidence,) = s.jobs.issue_job_evidence(PRODUCT, 17)
        assert evidence.job.job_id == receipt.provider_reference and not evidence.job.provider_entered
        assert s.slots.active_execution_ids(s.owner) == (evidence.job.implementation_execution_id,)
    else:
        assert result.cloud_submission_not_started, result
        assert not s.jobs.issue_job_evidence(PRODUCT, 17)
        build.assert_not_called()


@pytest.mark.parametrize("order, difficult", [([], False), ([], True), (["codex-cloud"], True)])
def test_unavailable_ordinary_pool_does_not_start_fresh_implementation(tmp_path, monkeypatch, order, difficult):
    from unittest.mock import patch

    from auto_coder.local_job_handoff import LocalJobStore

    s = DispatchScenario(tmp_path, monkeypatch)
    s.jobs = LocalJobStore()
    if difficult:
        s.env.github.family.issues[17]["labels"] = ["difficult"]
    configuration = LLMBackendConfiguration.load_from_dict({"backend": {"default": "codex", "order": order}, "backends": {"codex-cloud": {"backend_type": "codex-cloud"}}})
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: configuration)
    with (
        patch("auto_coder.cli_helpers.create_high_score_cloud_backend_manager", return_value=None),
        patch("auto_coder.cli_helpers.create_high_score_backend_manager", return_value=None),
        patch.object(issue_processor, "_take_issue_actions") as inline,
    ):
        result = s.engine_dispatch()

    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED
    if difficult:
        assert result.error == "No synchronous ordinary backend is configured for difficult Issue fallback"
    inline.assert_not_called()
    assert s.provider.calls == [] and s.retained() is None
    assert s.jobs.issue_job_evidence(PRODUCT, 17) == ()


@pytest.mark.parametrize("scoped", [False, True])
def test_registered_hosted_adapter(tmp_path, monkeypatch, scoped):
    from pathlib import Path

    from auto_coder import cli_helpers, llm_backend_config
    from auto_coder.local_job_handoff import LocalJobStore
    from tests.test_specification_product_verification import ProductScenario

    constructed = []

    def factory(clients, name):
        constructed.append(name)
        return object()

    s = DispatchScenario(tmp_path, monkeypatch, ProductScenario)
    s.jobs = LocalJobStore()
    s.env.github.family.issues[17]["labels"] = ["difficult"]
    monkeypatch.setitem(llm_backend_config.BACKEND_DEFINITIONS, "fixture-host", llm_backend_config.BackendDefinition(factory))
    base = tmp_path / "config.toml"
    base.write_text('[backend]\norder = ["alias"]\n[backend_with_high_score_cloud]\norder = ["alias"]\n[backends.alias]\nbackend_type = "fixture-host"\nenvironment_id = "global"\n')
    if scoped:
        override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text('[backends.alias]\nenvironment_id = "scoped"\n')
    config = LLMBackendConfiguration.load_from_file(str(base), repo_name=PRODUCT)
    monkeypatch.setattr(llm_backend_config, "get_llm_config", lambda **_: config)
    monkeypatch.setattr(cli_helpers, "get_llm_config", lambda **_: config)
    # The same configured alias follows only the registered execution mode.
    for mode, cloud, synchronous in (
        (llm_backend_config.BackendExecution.LOCAL, False, ["alias"]),
        (llm_backend_config.BackendExecution.REMOTE_TASK, True, []),
        (llm_backend_config.BackendExecution.HOSTED, True, ["alias"]),
    ):
        monkeypatch.setitem(llm_backend_config.BACKEND_DEFINITIONS, "fixture-host", llm_backend_config.BackendDefinition(factory, mode))
        assert llm_backend_config.is_cloud_mode_enabled(PRODUCT) is cloud
        assert config.get_local_pr_repair_backends() == synchronous
        assert config.get_active_noedit_backends() == synchronous
    assert not constructed
    result = s.engine_dispatch()
    if scoped:
        assert constructed == ["alias"]
        receipt = result.dispatch_result
        assert receipt and receipt.outcome is DispatchOutcome.LOCAL_ACCEPTED, result
        assert (receipt.provider, receipt.backend_name) == ("fixture-host", "alias")
        job = s.jobs.get(receipt.provider_reference)
        assert not job.provider_entered and job.upstream_incarnation == receipt.claim_incarnation
        assert s.slots.active_execution_ids(s.owner) == (job.implementation_execution_id,)
    else:
        assert result.cloud_submission_not_started and not constructed
        assert not s.jobs.issue_job_evidence(PRODUCT, 17)


@pytest.mark.usefixtures("_use_real_sleep")
@pytest.mark.parametrize("case", ["fresh", "single", "global", "depleted", "unbound", "stale", "successor"])
def test_difficult_cloud_entry(tmp_path, monkeypatch, case):
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    from auto_coder import llm_backend_config
    from auto_coder.codex_exec_cloud_progress import CloudProgressStore
    from auto_coder.codex_exec_cloud_push import staging_ref
    from auto_coder.codex_usage_checker import CodexWeeklyUsage
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobState, LocalJobStore
    from auto_coder.utils import CommandExecutor
    from tests.test_codex_exec_cloud_client import DONE, SECOND_THREAD_ID, START, THREAD, THREAD_ID, _message, _result, _stream_results
    from tests.test_specification_candidate_publication import git
    from tests.test_specification_product_verification import ProductScenario

    get_config = llm_backend_config.get_llm_config
    s = DispatchScenario(tmp_path, monkeypatch, ProductScenario)
    if case != "unbound":
        s.jobs = LocalJobStore()
    s.env.github.family.issues[17]["labels"] = [{"name": "difficult"}]
    base = tmp_path / "base.toml"
    base.write_text('[backend]\norder = ["codex"]\n[backends.hosted]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "global"\n')
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text('[backend_with_high_score_cloud]\norder = ["hosted"]\n' + ("" if case == "global" else '[backends.hosted]\nenvironment_id = "scoped"\n'))
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(base))
    monkeypatch.setattr(llm_backend_config, "_llm_config", None)
    monkeypatch.setattr(llm_backend_config, "get_llm_config", get_config)
    if case == "depleted":
        depleted = CodexWeeklyUsage(remaining_percent=0, reset_at=datetime.now(timezone.utc) + timedelta(days=1), minimum_remaining_percent=15)
        monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_weekly_usage", lambda **_: depleted)
    monkeypatch.delenv("AUTOCODER_CODEX_CLI", raising=False)
    calls = []
    run = CommandExecutor.run_command

    def intercept(cmd, *args, **kwargs):
        if cmd[0] != "codex":
            return run(cmd, *args, **kwargs)
        calls.append((cmd, kwargs["stdout_observer"].identity, kwargs["stdin_text"]))
        thread = THREAD if len(calls) == 1 else {"type": "thread.started", "thread_id": SECOND_THREAD_ID}
        return _stream_results(_result(thread, START, _message("CANNOT_FIX"), DONE))(**kwargs)

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(intercept))
    remote = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(s.env.p), str(remote))
    git(s.env.p, "remote", "set-url", "origin", str(remote))
    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(remote))
    monkeypatch.setenv("AUTO_CODER_DEFER_LOCAL_TESTS", "1")
    monkeypatch.chdir(s.env.p)
    if case in {"single", "successor"}:
        s.phase = "ordinary-admission"
        s.checks = 0
        engine = AutomationEngine(s.env.github, s.config)
        monkeypatch.setattr(engine, "_check_and_handle_closed_branch", lambda _: True)
        outcome = engine.process_single(PRODUCT, "issue", 17, explicit_only=True)
        assert outcome["target_reason"] == "Local implementation cannot_fix for issue #17", outcome
        (evidence,) = s.jobs.issue_job_evidence(PRODUCT, 17)
        job = evidence.job
        assert job.state is LocalJobState.SETTLED and job.invocation_outcome is InvocationOutcome.CANNOT_FIX
    if case == "successor":
        ((_, original, _),) = calls
        prior = CloudProgressStore().read(original.execution_id)
        assert (prior.status, prior.thread_id, original.job_id) == ("observed", THREAD_ID, job.job_id)
        _replace(s)
    if case != "single":
        result = s.engine_dispatch()
        assert len(calls) == (1 if case == "successor" else 0)
        if case not in {"fresh", "stale", "successor"}:
            assert result.cloud_submission_not_started, result
            if case == "depleted":
                assert "No configured high-score" in result.error
            else:
                assert result.dispatch_result.outcome is DispatchOutcome.DEFERRED
                assert result.dispatch_result.diagnostic == "no ranked dispatch candidates were supplied"
            assert not LocalJobStore().issue_job_evidence(PRODUCT, 17)
            return
        receipt = result.dispatch_result
        assert receipt and receipt.outcome is DispatchOutcome.LOCAL_ACCEPTED, result
        assert (receipt.backend_name, receipt.provider) == ("hosted", "codex-exec-cloud")
        events = {e.stage_id: e for e in get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events if e.execution_id == s.execution_id}
        assert events["issue.dispatch-route"].facts["route"] == "high-score-cloud"
        assert events["issue.dispatch.local-job"].facts["job_id"] == receipt.provider_reference
        if case == "stale":
            override.write_text(override.read_text().replace('environment_id = "scoped"', ""))
        runner = s.engine._get_issue_job_runtime(PRODUCT, s.slots).new_runner(capacity=1, job_ids=frozenset({receipt.provider_reference}))
        try:
            assert runner.poll() == 1
        finally:
            runner.close(wait=True)
        job = s.jobs.get(receipt.provider_reference)
        if case == "stale":
            assert job.invocation_outcome is InvocationOutcome.FAILED and not calls, job
            assert job.provider_entered and job.diagnostic == "provider raised"
            return
        assert job.upstream_incarnation == receipt.claim_incarnation
        assert s.slots.active_execution_ids(s.owner) == (job.implementation_execution_id,)
        selection = events["issue.dispatch.selection"].facts
        assert (selection["candidate_pool"], selection["backend_type"], selection["backend_name"]) == ("local", "codex-exec-cloud", "hosted")
        if case == "successor":
            (retry,) = s.routing.retry_requests(PRODUCT, 17)
            assert events["issue.specification-successor"].facts["attempt_id"] == retry.attempt_id
            assert "issue.manual-retry" not in events
            assert retry.status == "owned" and retry.attempt_id == job.upstream_attempt
            assert retry.ownership_reference == job.implementation_execution_id
            assert job.adopted_specification_id != evidence.job.adopted_specification_id
            assert job.workspace_path != evidence.job.workspace_path and not job.cloud_predecessor
            assert s.jobs.issue_job_evidence(PRODUCT, 17)[0] == evidence
        replay = s.engine_dispatch()
        if case == "successor":
            assert replay.target_outcome is ExplicitTargetOutcome.SKIPPED, replay
            assert s.routing.retry_requests(PRODUCT, 17) == (retry,)
        else:
            assert replay.target_outcome is ExplicitTargetOutcome.DEFERRED and "active execution already exists" in replay.actions[0]
    assert job.provider_entered and job.invocation_outcome is InvocationOutcome.CANNOT_FIX, job.diagnostic
    assert job.implementation_execution_id and job.adopted_specification_id == s.env.adoption.adoption_id
    assert job.cloud_edit_transport == "push"
    assert len(calls) == (2 if case == "successor" else 1)
    cmd, identity, prompt = calls[-1]
    assert cmd == ["codex", "exec", "--cloud", "--json", "--env", "scoped", "-"]
    assert identity.job_id == job.job_id and identity.execution_incarnation == job.execution_incarnation and not identity.requested_thread
    assert staging_ref(job, identity.execution_id) in prompt
    if case == "successor":
        assert "amended requirement" in prompt and THREAD_ID not in prompt
        assert identity.execution_id != original.execution_id and CloudProgressStore().read(original.execution_id) == prior
    else:
        assert "Record every accepted input." in prompt
    start = CloudProgressStore().read(identity.execution_id)
    assert (start.identity, start.status, start.thread_id) == (identity, "observed", SECOND_THREAD_ID if case == "successor" else THREAD_ID)
    assert not s.jobs.claim(job.job_id, "duplicate").acquired


@pytest.mark.parametrize("fault", ["running", "publication", "foreign", "invalid", "stale", "withdrawn", "manual"])
def test_difficult_successor_refusal(tmp_path, monkeypatch, fault):
    from dataclasses import replace
    from pathlib import Path

    from auto_coder import cli_helpers, llm_backend_config

    get_config = llm_backend_config.get_llm_config
    s = _local_attempt(tmp_path, monkeypatch, fault, backend="codex-exec-cloud")
    before = s.jobs.issue_job_evidence(PRODUCT, 17)
    _replace(s)
    s.env.github.family.issues[17]["labels"] = ["difficult"]
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text('[backend_with_high_score_cloud]\norder = ["hosted"]\n[backends.hosted]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "scoped"\n')
    base = tmp_path / "base.toml"
    base.write_text('[backend]\norder = ["codex"]\n')
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(base))
    monkeypatch.setattr(llm_backend_config, "get_llm_config", get_config)
    original = issue_processor._process_issue_high_score_cloud
    seen = []

    def dispatch(*args, **kwargs):
        retry = kwargs["retry_authority"]
        seen.append(retry)
        if fault == "foreign":
            kwargs["retry_authority"] = replace(retry, repository="other/repository")
        elif fault == "invalid":
            kwargs["retry_authority"] = replace(retry, attempt_id="forged")
        return original(*args, **kwargs)

    def build(**kwargs):
        if fault == "withdrawn":
            s.routing.record_implementation_not_started(PRODUCT, 17, seen[0].generation, "withdrawn", successor=seen[0])
        else:
            assert fault == "stale"
            s.slots.finish_execution(s.owner, seen[0].ownership_reference)

    monkeypatch.setattr(issue_processor, "_process_issue_high_score_cloud", dispatch)
    monkeypatch.setattr(cli_helpers, "build_backend_manager", build)
    options = dict(explicit_only=True, force=True, retry=True, retry_request_id="operator-request") if fault == "manual" else {}
    result = s.engine_dispatch(**options)
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED, result
    assert s.jobs.issue_job_evidence(PRODUCT, 17) == before
    if fault in {"stale", "withdrawn"}:
        retained = IssueDispatchGuard().inspect(result.dispatch_result.identity, import_legacy=False)
        assert retained.outcome is DispatchOutcome.DEFERRED and not retained.provider_reference
    else:
        assert len(IssueDispatchGuard().local_issue_handoffs(PRODUCT, 17)) == 1
    assert s.provider.calls == []
    if fault in {"running", "publication"}:
        assert not seen and not s.routing.retry_requests(PRODUCT, 17)
        assert "reconcile retained implementation" in result.actions[0]
    else:
        (owned,) = seen
        assert owned.status == "owned" and owned.ownership_reference
        if fault in {"stale", "withdrawn"}:
            assert result.dispatch_result.diagnostic == "Replacement execution lost retry ownership before handoff"
        elif fault == "manual":
            assert owned.request_id == "operator-request"
            assert result.dispatch_result.diagnostic == "no ranked dispatch candidates were supplied"
        else:
            assert result.dispatch_result.diagnostic.startswith("Deferred retry dispatch for issue #17:")


@pytest.mark.parametrize("case", ["unsupported", "hosted-timeout", "legacy-only", "timeout", "accepted", "missing", "late-error"])
def test_successor_cli(tmp_path, monkeypatch, case):
    from pathlib import Path

    from auto_coder import cli_helpers, codex_cloud_client, llm_backend_config
    from auto_coder.local_job_handoff import LocalJobStore
    from auto_coder.retry_dispatch import RetryDispatchRepository
    from auto_coder.utils import CommandExecutor, CommandResult
    from tests.test_codex_exec_cloud_client import DONE, START, THREAD, _message, _result, _stream_results

    # Restore production selection, manager and both clients after the
    # fixture seeds the stopped predecessor. Keep the isolated GitHub ports.
    get_config = llm_backend_config.get_llm_config
    client = codex_cloud_client.CodexCloudClient
    build = cli_helpers.build_backend_manager
    s = _local_attempt(tmp_path, monkeypatch, backend="codex-exec-cloud")
    (old,) = s.jobs.issue_job_evidence(PRODUCT, 17)
    _replace(s)
    monkeypatch.setattr(cli_helpers, "build_backend_manager", build)
    monkeypatch.setattr(codex_cloud_client, "CodexCloudClient", client)
    monkeypatch.setattr(codex_cloud_client, "codex_cloud_quota_allows_task", lambda **_: True)
    monkeypatch.setattr(llm_backend_config, "get_llm_config", get_config)
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text("""[backend]
order = ["legacy", "hosted"]
[backends.legacy]
backend_type = "codex-cloud"
environment_id = "old"
[backends.hosted]
backend_type = "codex-exec-cloud"
environment_id = "new"
""")
    if case == "legacy-only":
        override.write_text(override.read_text().replace('["legacy", "hosted"]', '["legacy"]'))
    # Warm the real base cache without either repository-only alias.
    base = tmp_path / "base.toml"
    base.write_text('[backend]\norder = ["codex"]\n')
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(base))
    monkeypatch.setattr(llm_backend_config, "_llm_config", None)
    with active_repo_context(None):
        cached = get_config()
    assert cached.get_backend_config("hosted") is None
    monkeypatch.delenv("AUTOCODER_CODEX_CLI", raising=False)

    task = "task_e_12345678901234567890123456789012"
    hosted = case in {"unsupported", "hosted-timeout"}
    calls = []
    starts = []
    run = CommandExecutor.run_command

    def intercept(cmd, *args, **kwargs):
        if cmd[0] != "codex":
            return run(cmd, *args, **kwargs)
        calls.append(cmd)
        if cmd[1] == "exec":
            starts.append((kwargs["stdout_observer"].identity, kwargs["stdin_text"]))
            if case == "hosted-timeout":
                return CommandResult(False, "", "Timed out after provider entry", 124, direct_process_complete=False)
            return _stream_results(_result(THREAD, START, _message("CANNOT_FIX"), DONE))(**kwargs)
        if hosted or case == "legacy-only" or (case == "late-error" and cmd[-1] != "--help"):
            return CommandResult(False, "", "error: unrecognized subcommand 'cloud'\n\nUsage: codex [OPTIONS] [PROMPT]", 2)
        if cmd[-1] == "--help":
            return CommandResult(True, "Usage: codex cloud exec [OPTIONS] [QUERY]", "", 0)
        if case == "timeout":
            raise TimeoutError("lost after send")
        return CommandResult(True, f"https://chatgpt.com/remote/{task}" if case == "accepted" else "", "", 0)

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(intercept))
    result = s.engine_dispatch()
    receipt = result.dispatch_result
    with active_repo_context(None):
        assert get_config() is cached and cached.get_backend_config("hosted") is None
    assert calls[0] == ["codex", "cloud", "exec", "--help"]
    assert receipt, result
    (retry,) = s.routing.retry_requests(PRODUCT, 17)
    assert receipt.identity.implementation_attempt_id == retry.attempt_id != old.job.upstream_attempt
    handoff = RetryDispatchRepository(PRODUCT).get(retry.request_id)
    s.jobs = LocalJobStore()
    assert s.jobs.issue_job_evidence(PRODUCT, 17)[0] == old
    if case == "legacy-only":
        assert receipt.outcome is DispatchOutcome.DEFERRED and result.cloud_submission_not_started
        assert retry.confirmed_unstarted and handoff is None and len(calls) == 1
        return
    assert not retry.confirmed_unstarted
    if not hosted:
        assert len(calls) == 2 and calls[1][:-1] == ["codex", "cloud", "exec", "--env", "old", "--branch", "main"]
        assert "amended requirement" in calls[1][-1]
        assert handoff.numeric_attempt == 1 and handoff.backend_name == "legacy"
        if case == "accepted":
            assert receipt.outcome is DispatchOutcome.REMOTE_ACCEPTED
            assert handoff.outcome == "accepted" and handoff.external_id == receipt.provider_reference == task
        else:
            assert receipt.outcome is DispatchOutcome.INDETERMINATE
            assert handoff.outcome == "indeterminate" and not handoff.external_id
            from auto_coder.implementation_retirement import RetirementStatus, evaluate_retirement_predicate
            from auto_coder.implementation_retirement_observer import collect_retirement_observation

            observed = collect_retirement_observation(s.owner, s.slots, s.env.github)
            assert f"retry-dispatch:{retry.request_id}" in {reason.boundary for reason in observed.collection_reasons}
            assert evaluate_retirement_predicate(observed).status is RetirementStatus.RETAINED_UNKNOWN
        # Even changing to a supported selector cannot supersede retained delivery.
        override.write_text(override.read_text().replace('["legacy", "hosted"]', '["hosted"]'))
        assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.DEFERRED
        assert RetryDispatchRepository(PRODUCT).get(retry.request_id) == handoff
        assert len(calls) == 2 and s.jobs.issue_job_evidence(PRODUCT, 17) == (old,)
        return
    assert receipt.outcome is DispatchOutcome.LOCAL_ACCEPTED and receipt.backend_name == "hosted"
    assert receipt.provider == "codex-exec-cloud" and handoff is None
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    assert [(e.stage_id, e.outcome) for e in events if e.execution_id == s.execution_id and e.stage_id in {"issue.dispatch.codex-cloud", "issue.dispatch.local-job"}] == [("issue.dispatch.codex-cloud", Outcome.SKIPPED.value), ("issue.dispatch.local-job", Outcome.ACCEPTED_HANDOFF.value)]
    from unittest.mock import patch

    from tests.test_dashboard_observability import _mounted_detail

    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 17, PRODUCT)
    assert diagram.index("Legacy codex cloud exec unavailable") < diagram.index("local implementation handoff")
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.SKIPPED
    assert len(calls) == 1

    _run_hosted_successor(s, tmp_path, monkeypatch, receipt, old, retry, calls, starts, case)


def _run_hosted_successor(s, tmp_path, monkeypatch, receipt, old, retry, calls, starts, case):
    from auto_coder.codex_exec_cloud_progress import CloudProgressStore
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobStore
    from tests.test_codex_exec_cloud_client import THREAD_ID
    from tests.test_specification_candidate_publication import git

    remote = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(s.env.p), str(remote))
    git(s.env.p, "remote", "set-url", "origin", str(remote))
    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(remote))
    monkeypatch.setenv("AUTO_CODER_DEFER_LOCAL_TESTS", "1")
    adapter = _poll_issue(s)
    job = LocalJobStore().get(receipt.provider_reference)
    assert job.provider_entered and job.workspace_path != old.job.workspace_path and not job.cloud_predecessor, job.diagnostic
    assert job.upstream_incarnation == receipt.claim_incarnation and job.implementation_execution_id == retry.ownership_reference
    assert not adapter.authorize_provider_entry(old.job)
    assert s.jobs.issue_job_evidence(PRODUCT, 17)[0] == old
    assert calls[1:] == [["codex", "exec", "--cloud", "--json", "--env", "new", "-"]]
    ((identity, prompt),) = starts
    assert "amended requirement" in prompt
    assert identity.job_id == job.job_id and identity.execution_incarnation == job.execution_incarnation
    start = CloudProgressStore().read(identity.execution_id)
    assert not identity.requested_thread
    assert not s.jobs.claim(job.job_id, "duplicate").acquired
    assert s.engine_dispatch().target_outcome is ExplicitTargetOutcome.SKIPPED
    assert len(calls) == 2
    if case == "hosted-timeout":
        assert job.invocation_outcome is InvocationOutcome.FAILED, job.diagnostic
        assert start.status == "unobserved" and not start.thread_id
        return
    assert job.invocation_outcome is InvocationOutcome.CANNOT_FIX
    assert s.jobs.get_result_artifact(job.result_reference).output == "CANNOT_FIX"
    assert (start.identity, start.status, start.thread_id) == (identity, "observed", THREAD_ID)


def _operator_scenario(tmp_path, monkeypatch, difficult, *, overlap=True):
    from pathlib import Path

    from auto_coder import llm_backend_config
    from auto_coder.local_job_handoff import LocalJobStore
    from tests.test_specification_candidate_publication import git
    from tests.test_specification_product_verification import ProductScenario

    get_config = llm_backend_config.get_llm_config
    s = DispatchScenario(tmp_path, monkeypatch, ProductScenario)
    s.env.github.get_issue_hierarchy_generation_strict = lambda *_: "stable"
    s.env.github.get_parent_issue_number_strict = lambda *_: None
    s.env.github.get_direct_sub_issues_strict = lambda *_: []
    s.env.github.get_open_sub_issues_strict = lambda *_: []
    monkeypatch.setattr("auto_coder.automation_engine.GitHubClient", type(s.env.github))
    s.jobs = LocalJobStore()
    for number in (71, 72):
        s.env.artifact(DOCUMENT + f"\nRevision {number}\n")
        s.env.adopt(f"revision-{number}", number)
    roles = WorkflowPrBindingRepository(PRODUCT)
    old = prior = None
    operations = ()
    s.phase = "ordinary-admission"
    if difficult:
        s.configuration.backend_with_high_score_cloud_order = ["codex-cloud"]
        s.env.github.family.issues[17].setdefault("labels", []).append({"name": "difficult"})
    if overlap:
        s.provider.lost = True
        first = s.engine_dispatch()
        assert first.dispatch_result and first.dispatch_result.outcome is DispatchOutcome.INDETERMINATE, first
        (old,) = CloudRunRepository(PRODUCT).list_for_issue(17)
        assert old.attempt == 0 and not old.task_id and not s.slots.active_execution_ids(s.owner)
        operations = s.operations()
        assert len(operations) == 1 and operations[0].phase != CodexWorkPhase.SETTLED
        assert s.engine_dispatch().dispatch_result is None
        (owner,) = s.slots.snapshot().owners
        assert owner.admission_pending and not owner.provider_sessions and not owner.implementation_prs
        (prior,) = roles.pending_implementation_bindings()
        assert prior.publication_attempt == old.product_publication_attempt
    monkeypatch.setattr(llm_backend_config, "get_llm_config", get_config)
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text('[backend]\norder = ["legacy", "hosted"]\n[backends.legacy]\nbackend_type = "codex-cloud"\nenvironment_id = "old"\n[backends.hosted]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "new"\n')
    monkeypatch.setattr(llm_backend_config, "_llm_config", None)
    monkeypatch.delenv("AUTOCODER_CODEX_CLI", raising=False)
    remote = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(s.env.p), str(remote))
    git(s.env.p, "remote", "set-url", "origin", str(remote))
    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(remote))
    monkeypatch.setenv("AUTO_CODER_DEFER_LOCAL_TESTS", "1")
    return s, remote, old, operations, roles, prior


@pytest.mark.parametrize("difficult", [False, True])
def test_operator_retry_unknown_submission(tmp_path, monkeypatch, difficult):
    from dataclasses import replace

    from auto_coder.codex_exec_cloud_progress import CloudProgressStore
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobStore
    from auto_coder.utils import CommandExecutor, CommandResult
    from tests.test_codex_exec_cloud_client import DONE, SECOND_THREAD_ID, START, THREAD, THREAD_ID, _message, _result, _stream_results
    from tests.test_specification_candidate_publication import git

    s, remote, old, operations, roles, prior = _operator_scenario(tmp_path, monkeypatch, difficult)
    starts = []
    probes = []
    run = CommandExecutor.run_command

    def intercept(cmd, *args, **kwargs):
        if cmd[0] != "codex":
            return run(cmd, *args, **kwargs)
        if cmd == ["codex", "cloud", "exec", "--help"]:
            probes.append(cmd)
            if len(probes) > 1:
                return CommandResult(True, "Usage: codex cloud exec", "", 0)
            return CommandResult(False, "", "unrecognized subcommand cloud", 2)
        assert cmd == ["codex", "exec", "--cloud", "--json", "--env", "new", "-"]
        starts.append(kwargs["stdout_observer"].identity)
        if len(starts) == 3:
            return CommandResult(False, "", "synthetic provider refusal", 1)
        thread = THREAD if len(starts) == 1 else dict(THREAD, thread_id=SECOND_THREAD_ID)
        return _stream_results(_result(thread, START, _message("CANNOT_FIX"), DONE))(**kwargs)

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(intercept))

    def retry(key):
        s.jobs = LocalJobStore()
        result = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id=key)
        assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, result.actions
        return result.dispatch_result.provider_reference

    one = retry("implementation-retry-one")
    generation = s.slots.implementation_generation(s.owner)
    assert s.routing.is_implementation_owned(PRODUCT, 17, generation)
    pending = s.routing.accept_retry_request("unresolved", PRODUCT, 17, generation)
    two = retry("implementation-retry-two")
    assert one != two
    assert probes == []
    from unittest.mock import patch

    from tests.test_dashboard_observability import _mounted_detail

    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 17, PRODUCT)
    assert diagram.index("manual retry authorized") < diagram.rindex("local implementation handoff")
    assert s.routing.retry_request("unresolved") == pending
    for key, job_id in (("implementation-retry-one", one), ("implementation-retry-two", two)):
        authority = s.routing.retry_request(key)
        job = s.jobs.get(job_id)
        assert s.slots.retry_acquisition_reference(s.owner, key, authority.attempt_id, generation) == authority.ownership_reference == job.implementation_execution_id
        assert authority.attempt_id == job.upstream_attempt
    assert s.engine_dispatch(explicit_only=True, force=True).dispatch_result is None
    replay = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="implementation-retry-one")
    assert replay.actions == ["Retry implementation-retry-one already transferred to a durable local job"]
    assert len(s.slots.active_execution_ids(s.owner)) == 2
    assert {s.jobs.get(key).implementation_execution_id for key in (one, two)} == set(s.slots.active_execution_ids(s.owner))
    for _ in range(2):
        _poll_issue(s)
    jobs = [s.jobs.get(key) for key in (one, two)]
    assert len(starts) == 2, [job.diagnostic for job in jobs]
    assert {start.job_id for start in starts} == {one, two}
    assert len({job.workspace_path for job in jobs}) == len({job.work_branch for job in jobs}) == 2
    for job in jobs:
        assert job.provider_entered and job.invocation_outcome is InvocationOutcome.CANNOT_FIX
        assert job.work_branch == f"issue-17-attempt-{job.upstream_attempt}" != prior.head_ref
    for start, thread_id in zip(starts, (THREAD_ID, SECOND_THREAD_ID), strict=True):
        progress = CloudProgressStore().read(start.execution_id)
        assert (progress.identity, progress.status, progress.thread_id) == (start, "observed", thread_id)
    assert roles.pending_implementation_bindings() == (prior,)
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [old]
    assert s.operations() == operations
    assert s.engine_dispatch().dispatch_result is None
    assert len(starts) == 2

    late = replace(old, submission_outcome="accepted", task_id="task_e_12345678901234567890123456789012")
    CloudRunRepository(PRODUCT).update_claim(late)
    git(remote, "update-ref", "refs/heads/" + prior.head_ref, s.env.product_sha)
    monkeypatch.chdir(s.env.p)
    engine = AutomationEngine(s.env.github, s.config)
    engine.local_job_store = LocalJobStore()
    engine.implementation_slots = ImplementationSlotRepository(PRODUCT, 2)
    outcome = engine.process_single(PRODUCT, "issue", 17, explicit_only=True, force=True, retry=True)
    assert len(starts) == 3, outcome["target_reason"]
    assert outcome["target_outcome"] == "failed", outcome
    assert outcome["target_reason"] == f"provider_unknown (hosted) for issue #17, job {starts[-1].job_id}"
    failed = s.jobs.get(starts[-1].job_id)
    assert s.jobs.get_result_artifact(failed.result_reference).output == "provider_unknown"
    assert "synthetic provider refusal" not in str(outcome)
    assert failed.diagnostic == "provider_unknown"
    assert s.routing.is_implementation_owned(PRODUCT, 17, generation)
    assert s.engine_dispatch().dispatch_result is None
    assert len(starts) == 3 and not probes
    assert [s.jobs.get(key) for key in (one, two)] == jobs
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [late]
    assert roles.pending_implementation_bindings() == (prior,)
    assert git(remote, "rev-parse", prior.head_ref) == s.env.product_sha


def _poll_issue(s):
    from auto_coder.invocation_admission import InvocationAdmissionGate
    from auto_coder.issue_local_job import IssueLocalJobAdapter, issue_job_authorization_ports
    from auto_coder.local_job_handoff import LocalJobKind
    from auto_coder.local_job_runner import LocalJobRunner

    ports = issue_job_authorization_ports(AutomationEngine(s.env.github, s.config))
    adapter = IssueLocalJobAdapter(ports, PRODUCT, s.jobs, s.slots, s.env.p)
    runner = LocalJobRunner(s.jobs, InvocationAdmissionGate(), repository=PRODUCT, capacity=1, adapters={LocalJobKind.ISSUE_IMPLEMENTATION: adapter})
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)
    return adapter


def test_operator_retry_preserves_running_adopted_job(tmp_path, monkeypatch):
    s = _local_attempt(tmp_path, monkeypatch, fault="running")
    (original,) = s.jobs.issue_job_evidence(PRODUCT, 17)
    assert original.job.provider_entered
    assert s.engine_dispatch().dispatch_result is None
    result = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="independent")
    assert result.dispatch_result and result.dispatch_result.outcome is DispatchOutcome.LOCAL_ACCEPTED, result.actions
    previous, current = s.jobs.issue_job_evidence(PRODUCT, 17)
    assert previous == original
    assert current.job.job_id == result.dispatch_result.provider_reference
    assert current.job.upstream_attempt != original.job.upstream_attempt
    assert set(s.slots.active_execution_ids(s.owner)) == {original.job.implementation_execution_id, current.job.implementation_execution_id}
    assert len(s.slots.active_execution_ids(s.owner)) == 2


@pytest.mark.parametrize("overlap", [True, False])
def test_difficult_operator_completed_job_publication(tmp_path, monkeypatch, overlap):
    import subprocess

    from auto_coder.codex_exec_cloud_push import staging_ref
    from auto_coder.local_execution_boundary import get_current_local_execution_boundary
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobState, LocalJobStore
    from auto_coder.utils import CommandExecutor, CommandResult
    from tests.test_codex_exec_cloud_client import DONE, START, THREAD, _message, _result
    from tests.test_specification_candidate_publication import git

    s, remote, old, operations, roles, prior = _operator_scenario(tmp_path, monkeypatch, True, overlap=overlap)
    monkeypatch.chdir(s.env.p)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tests@example.com")
    s.env.github.find_pr_by_head_branch_strict = lambda *_: None
    attempts = []
    pushes = []
    run = CommandExecutor.run_command
    git(remote, "config", "user.email", "tests@example.com")
    git(remote, "config", "user.name", "Tests")
    before = git(remote, "show-ref")

    def intercept(cmd, *args, **kwargs):
        if cmd[0] != "codex":
            return run(cmd, *args, **kwargs)
        assert cmd == ["codex", "exec", "--cloud", "--json", "--env", "new", "-"]
        identity = kwargs["stdout_observer"].identity
        job = LocalJobStore().get(identity.job_id)
        ref = staging_ref(job, identity.execution_id)
        assert job.provider_entered and ref in kwargs["stdin_text"]
        blob = git(remote, "hash-object", "-w", "--stdin", data="Updated contents\n")
        tree = git(remote, "mktree", data=f"100644 blob {blob}\tREADME.md\n")
        sha = git(remote, "commit-tree", tree, "-p", job.source_commit, "-m", "Synthetic hosted result")
        git(remote, "update-ref", ref, sha, "0" * 40)
        attempts.append((job.job_id, ref, sha))
        stream = _result(THREAD, START, _message(f"PUSHED_COMMIT: {sha}\nACTION_SUMMARY: Updated README"), DONE).stdout
        # Synthetic transport only. Observe an inert JSONL producer to exit.
        # No CLI, policy installation or descendant settlement is simulated.
        boundary = get_current_local_execution_boundary()
        assert boundary.turn_id == identity.execution_id
        observed = subprocess.run(["cat"], input=stream, capture_output=True, text=True, check=True, timeout=5)
        assert observed.stdout == stream and observed.stderr == ""
        kwargs["stdout_observer"](observed.stdout.encode())
        boundary.record_direct_process_completion(identity.invocation_id)
        boundary.record_violation_observation(identity.invocation_id)
        return CommandResult(True, observed.stdout, "", observed.returncode, direct_process_complete=True)

    def stop_before_push(**kwargs):
        pushes.append((kwargs, roles.pending_implementation_bindings()))
        return SimpleNamespace(success=False, stderr="synthetic transport unavailable")

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(intercept))
    monkeypatch.setattr("auto_coder.issue_job_finalizer.git_push", stop_before_push)
    engine = AutomationEngine(s.env.github, s.config)
    outcome = engine.process_single(PRODUCT, "issue", 17, explicit_only=True, force=True, retry=True)
    assert len(attempts) == 1, outcome
    ((job_id, ref, sha),) = attempts
    store = LocalJobStore()
    job = store.get(job_id)
    assert job.invocation_outcome is InvocationOutcome.COMPLETED, outcome
    assert job.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    assert outcome["target_outcome"] == "deferred", outcome
    artifact = store.get_execution_result_artifact(job_id, job.execution_incarnation)
    assert artifact.artifact_id == job.result_reference and "Updated README" in artifact.output
    assert store.get_effect_strict(job_id, job.execution_incarnation, "commit").state == "completed"
    assert git(remote, "show-ref").splitlines() == sorted([*before.splitlines(), f"{sha} {ref}"], key=lambda line: line.split()[1])
    if overlap:
        assert not pushes
        assert store.get_effect_strict(job_id, job.execution_incarnation, "push") is None
        assert roles.pending_implementation_bindings() == (prior,)
        restarted = AutomationEngine(s.env.github, s.config)
        (result,) = restarted._resume_local_issue_publications(PRODUCT, s.slots, job_id=job_id, origin="explicit-single-target")
        assert result.disposition == "pending" and not pushes
        assert store.get_execution_result_artifact(job_id, job.execution_incarnation) == artifact
        assert CloudRunRepository(PRODUCT).list_for_issue(17) == [old]
        assert s.operations() == operations
    else:
        ((request, (owned,)),) = pushes
        assert owned.publication_attempt == job_id
        assert owned.head_ref == request["branch"] == job.work_branch == f"issue-17-attempt-{job.upstream_attempt}"
        assert request["expected_remote_sha"] == "0" * 40
        assert store.get_effect_strict(job_id, job.execution_incarnation, "push").state == "indeterminate"
    assert len(attempts) == 1
    assert store.get_effect_strict(job_id, job.execution_incarnation, "pr_dispatch") is None
    assert git(remote, "show-ref").splitlines() == sorted([*before.splitlines(), f"{sha} {ref}"], key=lambda line: line.split()[1])

    if not overlap:
        from auto_coder.issue_job_finalizer import PublicationPendingReason

        # A different writer creates the work ref after the uncertain transport.
        work_ref = f"refs/heads/{job.work_branch}"
        git(remote, "update-ref", work_ref, job.source_commit, "0" * 40)
        restarted = AutomationEngine(s.env.github, s.config)
        (result,) = restarted._resume_local_issue_publications(PRODUCT, s.slots, job_id=job_id, origin="explicit-single-target")
        assert result.pending_reason is PublicationPendingReason.REMOTE_HEAD_CONFLICT
        assert git(remote, "rev-parse", work_ref) == job.source_commit
        assert len(pushes) == len(attempts) == 1
        assert roles.pending_implementation_bindings() == (owned,)
        assert store.get_execution_result_artifact(job_id, job.execution_incarnation) == artifact


def test_difficult_operator_needs_repository_environment(tmp_path, monkeypatch):
    from pathlib import Path

    from auto_coder import llm_backend_config
    from auto_coder.utils import CommandExecutor

    s, _, old, operations, roles, prior = _operator_scenario(tmp_path, monkeypatch, True)
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    override.write_text(override.read_text().replace('environment_id = "new"', ""))
    base = tmp_path / "base.toml"
    base.write_text('[backends.hosted]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "global"\n')
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(base))
    monkeypatch.setattr(llm_backend_config, "_llm_config", None)
    run = CommandExecutor.run_command

    def reject_cli(cmd, *args, **kwargs):
        if cmd[0] == "codex":
            pytest.fail("Unscoped Cloud invocation")
        return run(cmd, *args, **kwargs)

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(reject_cli))
    result = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="no-environment")
    assert result.target_outcome is ExplicitTargetOutcome.FAILED
    assert result.dispatch_result.outcome is DispatchOutcome.FAILED
    assert result.dispatch_result.diagnostic == "provider_unavailable"
    assert not s.jobs.issue_job_evidence(PRODUCT, 17)
    assert s.operations() == operations
    assert roles.pending_implementation_bindings() == (prior,)
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [old]


@pytest.mark.parametrize("case", ["invalid", "options", "absent", "local-first", "unknown", "failed", "accepted", "disabled", "quota", "restricted", "assigned"])
@pytest.mark.usefixtures("_use_real_sleep")
def test_operator_mixed_selection(tmp_path, monkeypatch, case):
    import os
    from pathlib import Path

    from auto_coder import llm_backend_config
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobStore
    from auto_coder.utils import CommandExecutor, CommandResult
    from tests.test_codex_exec_cloud_client import DONE, START, THREAD, _message, _result, _stream_results

    # CodexClient probes the executable directly, outside CommandExecutor.
    probe = tmp_path / "codex"
    probe.write_text('#!/bin/sh\n[ "$#" -eq 1 ] && [ "$1" = "--version" ] || exit 1\necho "codex-cli fixture"\n')
    probe.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    difficult = case in {"restricted", "assigned"}
    s, _, old, operations, roles, prior = _operator_scenario(tmp_path, monkeypatch, difficult)
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    order = '["local", "hosted"]' if case == "local-first" else '["hosted", "local"]'
    config = override.read_text().replace('["legacy", "hosted"]', order)
    if case in {"invalid", "disabled"}:
        config += "attempts = 2\n"
    if case == "options":
        config += 'options = ["--unsupported"]\n'
    if case == "quota":
        from auto_coder.codex_usage_checker import CodexWeeklyUsage

        monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_weekly_usage", lambda **_: CodexWeeklyUsage(remaining_percent=0))
    if case == "absent":
        config = config.replace('environment_id = "new"', "")
    config += '[backends.local]\nbackend_type = "codex"\n'
    config += 'options = ["--sandbox", "workspace-write", "--ask-for-approval", "never", "exec"]\n'
    if case == "disabled":
        config += "enabled = false\n"
    if difficult:
        selected = "legacy" if case == "restricted" else "hosted"
        config += f'[backend_with_high_score_cloud]\norder = ["{selected}"]\n'
    override.write_text(config)
    monkeypatch.setattr(llm_backend_config, "_llm_config", None)
    monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_account_type", lambda: "chatgpt")
    monkeypatch.chdir(s.env.p)
    run = CommandExecutor.run_command
    calls = []
    local_command = ["codex", "--sandbox", "workspace-write", "--ask-for-approval", "never", "exec", "-"]

    def intercept(cmd, *args, **kwargs):
        if cmd[0] != "codex":
            return run(cmd, *args, **kwargs)
        calls.append(cmd)
        if "--cloud" not in cmd:
            assert cmd == local_command
            return CommandResult(True, "CANNOT_FIX", "", 0, direct_process_complete=True)
        if case in {"unknown", "failed"}:
            return CommandResult(False, "", "sensitive diagnostic", 1, direct_process_complete=case == "failed")
        return _stream_results(_result(THREAD, START, _message("CANNOT_FIX"), DONE))(**kwargs)

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(intercept))
    engine = AutomationEngine(s.env.github, s.config)
    engine.implementation_slots = s.slots
    outcome = engine.process_single(PRODUCT, "issue", 17, explicit_only=True, force=True, retry=True)
    assert roles.pending_implementation_bindings() == (prior,)
    assert s.operations() == operations
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [old]
    assert "sensitive diagnostic" not in str(outcome)
    store = LocalJobStore()
    if case in {"disabled", "restricted", "quota"}:
        assert calls == []
        assert not store.issue_job_evidence(PRODUCT, 17)
        assert outcome["target_outcome"] == "failed" and "provider_unavailable" in outcome["target_reason"]
        return
    local = case in {"invalid", "options", "absent", "local-first"}
    assert calls == ([local_command] if local else [["codex", "exec", "--cloud", "--json", "--env", "new", "-"]]), (calls, outcome)
    (evidence,) = store.issue_job_evidence(PRODUCT, 17)
    job = evidence.job
    assert job.provider_entered and job.backend_name == ("local" if local else "hosted")
    if case in {"unknown", "failed"}:
        reason = "provider_unknown"
        assert job.diagnostic == reason
        assert store.get_result_artifact(job.result_reference).output == reason
        assert outcome["target_reason"] == f"{reason} (hosted) for issue #17, job {job.job_id}"
        assert outcome["target_outcome"] == "failed"
    else:
        assert job.invocation_outcome is InvocationOutcome.CANNOT_FIX, (job.diagnostic, outcome)


@pytest.mark.parametrize("mode", ["missing", "nonzero", "empty", "malformed", "timeout", "accepted-error"])
def test_operator_executable_receipt(tmp_path, monkeypatch, mode):
    import json
    import subprocess
    from pathlib import Path

    from auto_coder import llm_backend_config
    from auto_coder.codex_exec_cloud_progress import CloudProgressStore
    from auto_coder.invocation_process_supervisor import InvocationOutcome, InvocationProcessSupervisor, SupervisedInvocationResult, WriterState
    from auto_coder.local_job_handoff import LocalJobStore
    from tests.test_codex_exec_cloud_client import THREAD, THREAD_ID

    s, _, old, operations, roles, prior = _operator_scenario(tmp_path, monkeypatch, False)
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    override.write_text(override.read_text().replace('["legacy", "hosted"]', '["hosted", "local"]') + '[backends.local]\nbackend_type = "codex"\n')
    monkeypatch.setattr(llm_backend_config, "_llm_config", None)
    monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_account_type", lambda: "chatgpt")
    monkeypatch.chdir(s.env.p)
    executable = tmp_path / "offline-wrapper"
    marker = tmp_path / "entries"
    if mode != "missing":
        executable.write_text("""#!/bin/sh
echo entered >> "$MARKER"
echo 'private wrapper detail' >&2
case "$MODE" in
    nonzero) exit 17 ;;
    malformed) echo '{broken' ;;
    timeout) exec /bin/sleep 5 ;;
    accepted-error) echo "$THREAD"; exit 1 ;;
esac
""")
        executable.chmod(0o700)
    entries = []
    identities = []

    def offline(self, request, *, boundary):
        entries.append((request.executable, *request.arguments))
        observer = request.stdout_observer
        identities.append(observer.identity)
        assert request.prompt and observer.identity.invocation_id == request.invocation_id
        try:
            result = subprocess.run([str(executable), *request.arguments], cwd=request.cwd, input=request.prompt, capture_output=True, text=True, timeout=0.5, env={"MARKER": str(marker), "MODE": mode, "THREAD": json.dumps(THREAD)})
        except FileNotFoundError:
            return self._unavailable(request, "private wrapper detail")
        except subprocess.TimeoutExpired:
            return SupervisedInvocationResult(request.invocation_id, InvocationOutcome.TIMED_OUT, WriterState.DIRECT_PROCESS_STOPPED, -9, "", "", direct_process_complete=True, started=True, completed=True)
        observer(result.stdout.encode())
        status = InvocationOutcome.FAILED if result.returncode else InvocationOutcome.SUCCEEDED
        return SupervisedInvocationResult(request.invocation_id, status, WriterState.DIRECT_PROCESS_STOPPED, result.returncode, result.stdout, result.stderr, direct_process_complete=True, started=True, completed=True)

    monkeypatch.setattr(InvocationProcessSupervisor, "run", offline)
    engine = AutomationEngine(s.env.github, s.config)
    engine.implementation_slots = s.slots
    outcome = engine.process_single(PRODUCT, "issue", 17, explicit_only=True, force=True, retry=True)
    assert entries == [("codex", "exec", "--cloud", "--json", "--env", "new", "-")], outcome
    assert (marker.read_text() if marker.exists() else "") == ("" if mode == "missing" else "entered\n")
    store = LocalJobStore()
    (evidence,) = store.issue_job_evidence(PRODUCT, 17)
    job = evidence.job
    assert job.provider_entered and job.backend_name == "hosted"
    (identity,) = identities
    assert identity.job_id == job.job_id
    receipt = CloudProgressStore().read(identity.execution_id)
    assert receipt.identity == identity
    assert receipt.status == {"accepted-error": "observed", "malformed": "invalid"}.get(mode, "unobserved")
    assert receipt.thread_id == (THREAD_ID if mode == "accepted-error" else None)
    assert "private wrapper detail" not in str(outcome)
    reason = "provider_not_started" if mode == "missing" else "provider_unknown"
    assert outcome["target_outcome"] == "failed"
    assert outcome["target_reason"] == f"{reason} (hosted) for issue #17, job {job.job_id}"
    assert job.diagnostic == store.get_result_artifact(job.result_reference).output == reason
    assert roles.pending_implementation_bindings() == (prior,)
    assert s.operations() == operations
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [old]
    assert s.engine_dispatch().dispatch_result is None
    assert len(entries) == 1


@pytest.mark.parametrize("difficult", [False, True])
def test_native_operator_roll_forward(tmp_path, monkeypatch, difficult):
    """An unobserved native failure and an unsent retry retain separate audit records."""
    from pathlib import Path

    from auto_coder.codex_exec_cloud_progress import CloudProgressStore
    from auto_coder.local_job_handoff import LocalJobStore
    from auto_coder.managed_implementation_contract import bind_execution_adoption, is_operator_dispatch
    from auto_coder.utils import CommandExecutor, CommandResult
    from tests.test_codex_exec_cloud_client import DONE, START, THREAD, THREAD_ID, _message, _result, _stream_results

    s, *_ = _operator_scenario(tmp_path, monkeypatch, difficult, overlap=False)
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    pool = '[backend_with_high_score_cloud]\norder = ["hosted"]\n' if difficult else ""
    override.write_text(pool + '[backend]\norder = ["hosted"]\n[backends.hosted]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "original"\n')
    monkeypatch.chdir(s.env.p)
    run = CommandExecutor.run_command
    entries = []

    def offline(cmd, *args, **kwargs):
        if cmd[0] != "codex":
            return run(cmd, *args, **kwargs)
        entries.append((cmd, kwargs["stdout_observer"].identity))
        if len(entries) == 1:
            return CommandResult(False, "", "gRPC failure", 1, direct_process_complete=True)
        return _stream_results(_result(THREAD, START, _message("CANNOT_FIX"), DONE))(**kwargs)

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(offline))

    def process(**flags):
        engine = AutomationEngine(s.env.github, s.config)
        engine.implementation_slots = ImplementationSlotRepository(PRODUCT, 2)
        engine.local_job_store = LocalJobStore()
        return engine.process_single(PRODUCT, "issue", 17, explicit_only=True, **flags)

    s.checks = 0
    first = process()
    assert len(entries) == 1, first
    (original,) = s.jobs.issue_job_evidence(PRODUCT, 17)
    before = CloudProgressStore().read(entries[0][1].execution_id)
    assert before.status == "unobserved" and before.thread_id is None
    override.write_text(override.read_text().replace("original", "corrected"))
    dispatch = issue_processor._dispatch_issue_candidates

    def lose_scope(*args, **kwargs):
        assert kwargs["require_supervised"] and is_operator_dispatch(kwargs["retry_authority"])
        with bind_execution_adoption(s.env.adoption):
            return dispatch(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(issue_processor, "_dispatch_issue_candidates", lose_scope)
        deferred = process(force=True, retry=True)
    assert "no ranked dispatch candidates" in deferred["target_reason"], deferred
    pending = s.engine_dispatch(force=True, explicit_only=True)
    assert pending.dispatch_result is None and len(entries) == 1
    (unsent,) = s.routing.retry_requests(PRODUCT, 17)
    assert not is_operator_dispatch(unsent)
    assert unsent.status == "owned" and not s.slots.active_execution_ids(s.owner)
    assert s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id=unsent.request_id).target_outcome is ExplicitTargetOutcome.DEFERRED
    outcome = process(force=True, retry=True)
    assert len(entries) == 2, outcome
    assert [cmd for cmd, _ in entries] == [["codex", "exec", "--cloud", "--json", "--env", env, "-"] for env in ("original", "corrected")]
    old, new = s.jobs.issue_job_evidence(PRODUCT, 17)
    assert old == original and CloudProgressStore().read(before.identity.execution_id) == before
    retained, fresh = s.routing.retry_requests(PRODUCT, 17)
    assert retained == unsent and fresh.request_id != retained.request_id
    assert fresh.generation == retained.generation == original.job.owner_generation
    assert fresh.ownership_reference == new.job.implementation_execution_id != retained.ownership_reference
    assert new.job.upstream_attempt == fresh.attempt_id != retained.attempt_id
    identity = entries[1][1]
    assert identity.job_id == new.job.job_id and not identity.requested_thread
    assert CloudProgressStore().read(identity.execution_id).thread_id == THREAD_ID
    assert s.engine_dispatch().dispatch_result is None and len(entries) == 2


@pytest.mark.parametrize("fault", ["automatic", "forged", "missing", "lease"])
def test_operator_request_fencing(tmp_path, monkeypatch, fault):
    from dataclasses import replace
    from pathlib import Path

    from auto_coder import cli_helpers

    s, _, old, operations, roles, prior = _operator_scenario(tmp_path, monkeypatch, True)
    override = Path.home() / ".auto-coder" / PRODUCT / "llm_config.toml"
    override.write_text(override.read_text() + '[backend_with_high_score_cloud]\norder = ["hosted"]\n')
    key = "specification-successor-" + s.slots.implementation_generation(s.owner) if fault == "automatic" else "implementation-retry-operator"
    dispatch = issue_processor._dispatch_issue_candidates
    builds = []

    def tamper(*args, **kwargs):
        assert kwargs["require_supervised"]
        if fault == "forged":
            kwargs["retry_authority"] = replace(kwargs["retry_authority"], ownership_reference="foreign")
        if fault == "missing":
            kwargs["retry_authority"] = None
        return dispatch(*args, **kwargs)

    def expire(**kwargs):
        builds.append(kwargs["primary_backend"])
        s.slots.finish_execution(s.owner, s.routing.retry_request(key).ownership_reference)

    monkeypatch.setattr(issue_processor, "_dispatch_issue_candidates", tamper)
    monkeypatch.setattr(cli_helpers, "build_backend_manager", expire)
    result = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id=key)
    assert result.target_outcome is ExplicitTargetOutcome.DEFERRED, result
    assert builds == (["hosted"] if fault == "lease" else [])
    if fault == "lease":
        assert result.dispatch_result.diagnostic == "Replacement execution lost retry ownership before handoff"
    if fault == "automatic":
        assert s.routing.retry_request(key) is None
    assert not s.jobs.issue_job_evidence(PRODUCT, 17)
    assert not s.slots.active_execution_ids(s.owner)
    assert roles.pending_implementation_bindings() == (prior,)
    assert s.operations() == operations
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [old]
