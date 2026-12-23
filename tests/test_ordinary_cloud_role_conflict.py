"""Publication exclusion at the ordinary Issue provider boundary."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest

from auto_coder.cloud_run import CloudRunRepository
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.issue_dispatch import DispatchOutcome, IssueDispatchGuard
from auto_coder.retry_dispatch import RetryDispatchRepository
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_ordinary_cloud_read_deferral import PRODUCT, DispatchScenario

pytestmark = [pytest.mark.usefixtures("_use_real_commands"), pytest.mark.real_specification_repository_admission]


def test_lost_submission_then_distinct_unsent_retry(tmp_path, monkeypatch):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.provider.lost = True
    first = s.engine_dispatch()
    assert first.dispatch_result.outcome is DispatchOutcome.INDETERMINATE
    prior = s.retained()
    roles = WorkflowPrBindingRepository(PRODUCT)
    role = roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION)
    assert role.disposition is WorkflowBindingDisposition.RESERVED
    (run,) = CloudRunRepository(PRODUCT).list_for_issue(17)
    assert run.attempt == 0 and not run.task_id and run.submission_outcome == "indeterminate"
    assert role.binding.publication_attempt == run.product_publication_attempt
    assert role.binding.pr_number is None
    operations = s.operations()
    s.provider.lost = False
    retry = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="distinct")
    handoff = RetryDispatchRepository(PRODUCT).get("distinct")
    assert s.provider.calls == [(PRODUCT, "main")]
    assert handoff and handoff.numeric_attempt == 1 and not handoff.external_id, retry
    assert retry.dispatch_result.outcome is DispatchOutcome.DEFERRED, (retry, handoff)
    assert handoff.outcome == "definitely-not-started"
    assert retry.cloud_submission_not_started
    assert IssueDispatchGuard().inspect(retry.dispatch_result.identity, import_legacy=False) is None
    assert s.retained() == prior
    assert s.operations() == operations
    assert roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION) == role
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == [run]
    assert roles.pending_implementation_bindings() == (role.binding,)
    assert role.binding.publication_attempt in handoff.diagnostic == retry.dispatch_result.diagnostic
    assert not s.routing.implementation_not_started(PRODUCT, 17, handoff.generation)
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    (event,) = [event for event in events if event.execution_id == s.execution_id and event.stage_id == "issue.dispatch.codex-cloud"]
    assert event.outcome == Outcome.DEFERRED.value
    assert event.facts["provider_started"] is False and event.facts["reason"] == "implementation publication role already owned"
    from tests.test_dashboard_observability import _mounted_detail

    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 17, PRODUCT)
    assert "Codex Cloud dispatch<br/>kind: stage-result<br/>outcome: deferred" in diagram
    s.engine_dispatch()
    assert s.provider.calls == [(PRODUCT, "main")]


@pytest.mark.parametrize("pause", ["claimed", "sending"])
def test_competing_publication_and_dispatch_during_send(tmp_path, monkeypatch, pause):
    s = DispatchScenario(tmp_path, monkeypatch)
    entered, release = Event(), Event()
    boundary, method = (CloudRunRepository, "acquire_submission_claim") if pause == "claimed" else (s.provider, "submit_task")
    original = getattr(boundary, method)

    def held(*args, **kwargs):
        if pause == "sending":
            (pending,) = WorkflowPrBindingRepository(PRODUCT).pending_implementation_bindings()
            assert pending.pr_number is None and pending.state == "reserved"
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(15)
        return result

    monkeypatch.setattr(boundary, method, held)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(s.dispatch)
        try:
            assert entered.wait(10)
            roles = WorkflowPrBindingRepository(PRODUCT)
            (role,) = roles.pending_implementation_bindings()
            (run,) = CloudRunRepository(PRODUCT).list_for_issue(17)
            assert role.publication_attempt == run.product_publication_attempt
            assert run.submission_outcome == "indeterminate" and not run.task_id
            rival = roles.reserve(
                target_branch="main",
                head_repository=PRODUCT,
                head_ref="competing-head",
                purpose=WorkflowPrPurpose.IMPLEMENTATION,
                members=(17,),
                publication_attempt="competing-publication",
                specification_repository=role.specification_repository,
                specification_branch=role.specification_branch,
            )
            assert rival.disposition is WorkflowBindingDisposition.CONFLICT and rival.binding == role
            assert s.dispatch().result.claim_incarnation == run.implementation_incarnation
            assert s.provider.calls == ([] if pause == "claimed" else [(PRODUCT, "main")])
        finally:
            release.set()
        assert worker.result().result.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert s.dispatch().result.provider_reference == "task-isolated"
    assert roles.pending_implementation_bindings() == (role,)
    assert s.provider.calls == [(PRODUCT, "main")]


def test_changed_retry_claim_cannot_be_settled_as_unsent(tmp_path, monkeypatch):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.provider.lost = True
    assert s.engine_dispatch().dispatch_result.outcome is DispatchOutcome.INDETERMINATE
    reserve = WorkflowPrBindingRepository.reserve

    def changed(self, **kwargs):
        result = reserve(self, **kwargs)
        if result.disposition is WorkflowBindingDisposition.CONFLICT:
            RetryDispatchRepository(PRODUCT).record_outcome("changed", "indeterminate", diagnostic="concurrent evidence")
        return result

    monkeypatch.setattr(WorkflowPrBindingRepository, "reserve", changed)
    retry = s.engine_dispatch(explicit_only=True, force=True, retry=True, retry_request_id="changed")
    handoff = RetryDispatchRepository(PRODUCT).get("changed")
    assert (handoff.outcome, handoff.diagnostic) == ("indeterminate", "concurrent evidence")
    assert retry.dispatch_result.outcome is DispatchOutcome.INDETERMINATE
    assert not retry.cloud_submission_not_started
    assert s.provider.calls == [(PRODUCT, "main")]


@pytest.mark.parametrize("boundary", ["setup", "registration"])
def test_fresh_accounting_refusal_precedes_publication(tmp_path, monkeypatch, boundary):
    s = DispatchScenario(tmp_path, monkeypatch)
    roles = WorkflowPrBindingRepository(PRODUCT)
    seen = []

    def refuse(*args, **kwargs):
        seen.append(roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION).disposition)
        raise RuntimeError("synthetic accounting refusal")

    path = "auto_coder.codex_work_fence.production_codex_issue_fence" if boundary == "setup" else "auto_coder.codex_work_accounting.CodexWorkAccounting.register"
    monkeypatch.setattr(path, refuse)
    result = s.engine_dispatch()
    assert "synthetic accounting refusal" in " ".join(result.actions)
    assert s.provider.calls == []
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == []
    assert seen == [WorkflowBindingDisposition.NOT_FOUND]
    assert roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION).disposition is WorkflowBindingDisposition.NOT_FOUND
    assert roles.pending_implementation_bindings() == ()
    assert result.dispatch_result.outcome is DispatchOutcome.DEFERRED
    assert not result.dispatch_result.tracking_complete
    assert s.retained().outcome is DispatchOutcome.DEFERRED
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    (event,) = [event for event in events if event.execution_id == s.execution_id and event.stage_id == "issue.dispatch.codex-cloud"]
    assert event.outcome == Outcome.DEFERRED.value
    assert event.facts["provider_started"] is False and event.facts["reason"] == "accounting refused before fenced entry"


def test_rival_wins_before_fenced_publication(tmp_path, monkeypatch):
    from auto_coder.codex_work_accounting import CodexWorkAccounting, CodexWorkPhase
    from tests.test_managed_implementation_contract import PAIR

    s = DispatchScenario(tmp_path, monkeypatch)
    roles = WorkflowPrBindingRepository(PRODUCT)
    register = CodexWorkAccounting.register
    winners = []

    def competing_registration(self, *args, **kwargs):
        registration = register(self, *args, **kwargs)
        winner = roles.reserve(
            target_branch="main",
            head_repository=PRODUCT,
            head_ref="competing-head",
            purpose=WorkflowPrPurpose.IMPLEMENTATION,
            members=(17,),
            publication_attempt="competing-publication",
            specification_repository=PAIR.specification.canonical_name,
            specification_branch=PAIR.specification.target_branch,
        )
        winners.append(winner)
        return registration

    monkeypatch.setattr(CodexWorkAccounting, "register", competing_registration)
    result = s.dispatch().result
    (winner,) = winners
    assert winner.disposition is WorkflowBindingDisposition.RESERVED
    assert result.outcome is DispatchOutcome.DEFERRED and result.publication_blocked
    assert s.retained() is None
    assert roles.pending_implementation_bindings() == (winner.binding,)
    assert s.provider.calls == CloudRunRepository(PRODUCT).list_for_issue(17) == []
    (operation,) = s.operations()
    assert operation.phase is CodexWorkPhase.SETTLED and operation.definite_non_delivery
