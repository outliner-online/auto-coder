"""Ordinary managed explicit retry through engine admission and durable ownership."""

import pytest

from auto_coder.cloud_run import CloudRunRepository
from auto_coder.codex_cloud_client import CodexSubmissionOutcome, CodexSubmissionResult
from auto_coder.codex_work_reconstruction import production_codex_reconstructor
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.issue_dispatch import DispatchOutcome, IssueDispatchGuard
from auto_coder.retry_dispatch import RetryDispatchRepository
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_ordinary_cloud_read_deferral import PRODUCT, DispatchScenario

pytestmark = [pytest.mark.usefixtures("_use_real_commands"), pytest.mark.real_specification_repository_admission]


def _retry(s):
    return s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="managed-retry")


def _prior(s, monkeypatch, prior):
    roles = WorkflowPrBindingRepository(PRODUCT)
    if prior == "refused":
        with monkeypatch.context() as local:
            calls = []

            def refused(*args, **kwargs):
                calls.append(roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION).binding)
                return CodexSubmissionResult(CodexSubmissionOutcome.DEFINITELY_NOT_SUBMITTED, diagnostic="synthetic refusal")

            local.setattr(s.provider, "submit_task", refused)
            first = s.engine_dispatch()
            assert first.cloud_submission_not_started, first
            (role,) = calls
            assert roles._read()["bindings"][role.binding_id]["state"] == "withdrawn"
            assert s.retained() is None
    assert roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION).disposition is WorkflowBindingDisposition.NOT_FOUND
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == []
    return roles


@pytest.mark.parametrize("prior", ["none", "refused"])
def test_nonconflicting_retry_setup_refusal(tmp_path, monkeypatch, prior):
    s = DispatchScenario(tmp_path, monkeypatch)
    roles = _prior(s, monkeypatch, prior)
    history = roles._read()["bindings"]
    seen = []

    def refuse(*args, **kwargs):
        seen.append(roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION))
        raise RuntimeError("explicit setup refused")

    monkeypatch.setattr("auto_coder.codex_work_fence.production_codex_issue_fence", refuse)
    result = _retry(s)
    assert "explicit setup refused" in " ".join(result.actions), result
    handoff = RetryDispatchRepository(PRODUCT).get("managed-retry")
    assert handoff.numeric_attempt == 1 and handoff.attempt_id == result.dispatch_result.identity.implementation_attempt_id
    assert s.provider.calls == CloudRunRepository(PRODUCT).list_for_issue(17) == []
    (at_setup,) = seen
    assert at_setup.disposition is WorkflowBindingDisposition.RESERVED
    assert at_setup.binding.publication_attempt == handoff.launch_config["publication_attempt"]
    assert at_setup.binding.pr_number is None
    assert roles.pending_implementation_bindings() == ()
    records = roles._read()["bindings"]
    assert records.pop(at_setup.binding.binding_id)["state"] == "withdrawn"
    assert records == history
    assert handoff.outcome == "definitely-not-started" and not handoff.suppresses_creation
    assert result.dispatch_result.outcome is DispatchOutcome.DEFERRED and result.cloud_submission_not_started
    assert IssueDispatchGuard().inspect(result.dispatch_result.identity, import_legacy=False) is None
    assert not s.routing.implementation_not_started(PRODUCT, 17, handoff.generation)
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    (event,) = [event for event in events if event.execution_id == s.execution_id and event.stage_id == "issue.dispatch.codex-cloud"]
    assert event.outcome == Outcome.DEFERRED.value
    assert event.facts["provider_started"] is False and event.facts["reason"] == "accounting refused before fenced entry"
    receipt = production_codex_reconstructor(PRODUCT, 17).reconstruct()
    assert receipt.complete and receipt.operations == ()
    assert _retry(s).dispatch_result is None
    assert RetryDispatchRepository(PRODUCT).get("managed-retry") == handoff
    assert s.provider.calls == [] and len(seen) == 1


@pytest.mark.parametrize("fault", ["published", "changed", "role-write", "claim-write", "retry-write", "replayed"])
def test_uncertain_retry_withdrawal_stays_suppressing(tmp_path, monkeypatch, fault):
    s = DispatchScenario(tmp_path, monkeypatch)
    roles = _prior(s, monkeypatch, "none")
    seen = []

    if fault == "replayed":
        reserve = WorkflowPrBindingRepository.reserve

        def replay(self, **kwargs):
            reserve(self, **kwargs)
            return reserve(self, **kwargs)

        monkeypatch.setattr(WorkflowPrBindingRepository, "reserve", replay)

    def unavailable(*args):
        raise OSError("injected persistence failure")

    def refuse(*args, **kwargs):
        (role,) = roles.pending_implementation_bindings()
        seen.append(role)
        if fault == "published":
            roles.confirm(role.binding_id, 31, repository=PRODUCT, target_branch="main", head_repository=PRODUCT, head_ref=role.head_ref)
        elif fault == "changed":
            RetryDispatchRepository(PRODUCT).record_outcome("managed-retry", "indeterminate", diagnostic="concurrent evidence")
        elif fault == "retry-write":
            journal = RetryDispatchRepository(PRODUCT)
            with journal._connection as db:
                db.execute("CREATE TRIGGER refuse_unsent BEFORE UPDATE ON retry_handoffs BEGIN SELECT RAISE(FAIL, 'synthetic retry write failure'); END")
        elif fault in {"role-write", "claim-write"}:
            monkeypatch.setattr(WorkflowPrBindingRepository, "_write" if fault == "role-write" else "_write_member_claims", unavailable)
        raise RuntimeError("explicit setup refused")

    monkeypatch.setattr("auto_coder.codex_work_fence.production_codex_issue_fence", refuse)
    result = _retry(s)
    (role,) = seen
    handoff = RetryDispatchRepository(PRODUCT).get("managed-retry")
    assert handoff.outcome == ("indeterminate" if fault == "changed" else "claimed")
    assert result.dispatch_result.outcome is DispatchOutcome.INDETERMINATE
    assert not result.cloud_submission_not_started
    if fault == "published":
        assert roles.get_by_pr(31).binding.binding_id == role.binding_id
    elif fault == "claim-write":
        assert roles._read()["bindings"][role.binding_id]["state"] == "withdrawn"
        assert any(item["binding_id"] == role.binding_id for item in roles._read_member_claims()["claims"].values())
    else:
        assert roles.pending_implementation_bindings() == (role,)
    _retry(s)
    assert len(seen) == 1 and s.provider.calls == []
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == []


@pytest.mark.parametrize("lost", [False, True])
def test_retry_submission_retains_role_and_reconstruction(tmp_path, monkeypatch, lost):
    s = DispatchScenario(tmp_path, monkeypatch)
    roles = _prior(s, monkeypatch, "refused")
    s.provider.lost = lost
    submit = s.provider.submit_task
    seen = []

    def intercepted(*args, **kwargs):
        (role,) = roles.pending_implementation_bindings()
        (run,) = CloudRunRepository(PRODUCT).list_for_issue(17)
        assert run.product_publication_attempt == role.publication_attempt and run.attempt == 1
        seen.append(role)
        return submit(*args, **kwargs)

    monkeypatch.setattr(s.provider, "submit_task", intercepted)
    result = _retry(s)
    assert result.dispatch_result.outcome is (DispatchOutcome.INDETERMINATE if lost else DispatchOutcome.REMOTE_ACCEPTED), result
    (role,) = seen
    handoff = RetryDispatchRepository(PRODUCT).get("managed-retry")
    assert handoff.outcome == ("indeterminate" if lost else "accepted")
    assert any(op.kind == "retry" and op.source_request_id == handoff.request_id for op in s.operations())
    receipt = production_codex_reconstructor(PRODUCT, 17).reconstruct()
    assert receipt.complete
    assert {(op.kind, op.source_request_id) for op in receipt.operations} == {("retry", handoff.request_id), ("submission", role.publication_attempt)}
    _retry(s)
    assert roles.pending_implementation_bindings() == (role,)
    assert s.provider.calls == [(PRODUCT, "main")]


def test_ambiguous_prior_stops_retry_before_accounting(tmp_path, monkeypatch):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.provider.lost = True
    assert s.engine_dispatch().dispatch_result.outcome is DispatchOutcome.INDETERMINATE
    roles = WorkflowPrBindingRepository(PRODUCT)
    (prior,) = roles.pending_implementation_bindings()
    operations = s.operations()
    (run,) = CloudRunRepository(PRODUCT).list_for_issue(17)
    assert prior.publication_attempt == run.product_publication_attempt
    setup = []

    def refuse(*args, **kwargs):
        setup.append(args)
        raise RuntimeError("setup should not run")

    monkeypatch.setattr("auto_coder.codex_work_fence.production_codex_issue_fence", refuse)
    result = _retry(s)
    assert setup == []
    assert result.target_outcome.value == "deferred" and result.dispatch_result.outcome is DispatchOutcome.DEFERRED
    assert result.dispatch_result.publication_blocked and result.cloud_submission_not_started
    assert RetryDispatchRepository(PRODUCT).get("managed-retry").outcome == "definitely-not-started"
    # The public entry point must also report the blocking publication, not an unavailable provider.
    monkeypatch.chdir(s.env.p)
    outcome = s.engine.process_single(PRODUCT, "issue", 17, explicit_only=True, force=True, retry=True)
    assert outcome["target_outcome"] == "deferred" and prior.publication_attempt in outcome["target_reason"], outcome
    assert setup == []
    assert roles.pending_implementation_bindings() == (prior,)
    assert s.operations() == operations
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [run]
    assert s.provider.calls == [(PRODUCT, "main")]
