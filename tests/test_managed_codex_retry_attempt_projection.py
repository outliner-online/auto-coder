"""Managed legacy Cloud retries keep journal authority when display is unavailable."""

from dataclasses import replace
from pathlib import Path

import pytest
from loguru import logger

from auto_coder import issue_processor
from auto_coder.attempt_manager import increment_attempt
from auto_coder.cloud_manager import CloudManager, CloudTaskBinding
from auto_coder.cloud_run import CloudRun, CloudRunRepository
from auto_coder.codex_cloud_client import CodexSubmissionOutcome, CodexSubmissionResult
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.issue_dispatch import DispatchOutcome
from auto_coder.issue_stage_routing import IssueStageRoutingStore
from auto_coder.managed_family_admission import managed_family_gate
from auto_coder.retry_dispatch import RetryDispatchRepository
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_managed_implementation_contract import PAIR, PRODUCT
from tests.test_ordinary_cloud_read_deferral import DispatchScenario

pytestmark = [pytest.mark.usefixtures("_use_real_commands"), pytest.mark.real_specification_repository_admission]


def authorize(s, request_id):
    routing = IssueStageRoutingStore(Path.home() / ".auto-coder" / "issue-stage-routing.sqlite3")
    s.phase = "ordinary-admission"
    gate = managed_family_gate(s.env.github, PRODUCT, 17)
    assert gate.eligible, gate
    generation = gate.generation
    routing.accept_retry_request(request_id, PRODUCT, 17, generation)
    predecessor = CloudManager(PRODUCT).get_binding(17)
    routing.capture_retry_predecessor(request_id, predecessor.provider if predecessor else None, predecessor.task_id if predecessor else None, predecessor.backend_name if predecessor else None)
    authority = routing.mark_retry_owned(request_id, f"execution-{request_id}")
    SpecificationPairStore().bind(17, authority.attempt_id, PAIR)
    return authority


@pytest.fixture
def projection_failure(monkeypatch):
    messages = []
    sink = logger.add(lambda message: messages.append(str(message)))
    yield messages
    logger.remove(sink)


def fail_projection(s, monkeypatch, failure):
    """Fail only the optional helper, leaving repository-bound native reads live."""
    comments = s.env.github.add_comment_to_issue
    singleton = GitHubClient.get_instance
    projecting = False

    def get_instance(*args, **kwargs):
        if projecting and failure == "initialization":
            raise ValueError("GitHub token is required on first call to get_instance()")
        return singleton(*args, **kwargs)

    def write(repository, number, body):
        if body.startswith("Auto-Coder Attempt:"):
            raise OSError("attempt comment response lost; display unconfirmed")
        return comments(repository, number, body)

    def project(*args, **kwargs):
        nonlocal projecting
        projecting = True
        try:
            if failure == "confirmation":
                return None
            return increment_attempt(*args, **kwargs)
        finally:
            projecting = False

    monkeypatch.setattr(GitHubClient, "get_instance", get_instance)
    monkeypatch.setattr(s.env.github, "add_comment_to_issue", write)
    monkeypatch.setattr(issue_processor, "increment_attempt", project)


@pytest.mark.parametrize("failure", ["initialization", "write", "confirmation"])
def test_missing_projection_dispatches_allocated_attempt_once_and_replays(tmp_path, monkeypatch, projection_failure, failure):
    s = DispatchScenario(tmp_path, monkeypatch)
    authority = authorize(s, "request-first")
    fail_projection(s, monkeypatch, failure)

    first = s.dispatch(authority)
    handoff = RetryDispatchRepository(PRODUCT).get(authority.request_id)
    assert first.result.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert first.result.provider_reference == "task-isolated"
    assert handoff.numeric_attempt == 1
    assert (handoff.outcome, handoff.external_id, handoff.attempt_id, handoff.generation) == ("accepted", "task-isolated", authority.attempt_id, authority.generation)
    run = CloudRunRepository(PRODUCT).get(17, 1)
    assert (run.attempt, run.publication_head_ref, run.launch_identity) == (1, "issue-17-attempt-1-codex-cloud", authority.request_id)
    assert (run.adoption_id, run.implementation_attempt, run.implementation_incarnation) == (s.env.adoption.adoption_id, authority.attempt_id, first.result.claim_incarnation)
    assert CloudManager(PRODUCT).get_binding(17) == CloudTaskBinding("codex-cloud", "task-isolated", "codex-cloud")
    assert s.comments == [(PRODUCT, 17, "I started a Codex Cloud task to work on this issue. Task ID: task-isolated\n\nhttps://example.invalid/task-isolated")]
    assert any("attempt comment display is unconfirmed" in message and "continuing with durable attempt 1" in message for message in projection_failure)
    if failure == "initialization":
        assert any("GitHub token is required on first call to get_instance()" in message for message in projection_failure)
    events = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=17).events
    (event,) = [event for event in events if event.execution_id == s.execution_id and event.stage_id == "issue.dispatch.codex-cloud"]
    assert event.outcome == Outcome.ACCEPTED_HANDOFF.value
    assert event.facts["task_id"] == "task-isolated"

    replay = s.dispatch(authority)
    assert replay.result.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert replay.result.provider_reference == "task-isolated"
    assert replay.result.claim_incarnation == first.result.claim_incarnation
    assert s.provider.calls == [(PRODUCT, "main")]
    assert RetryDispatchRepository(PRODUCT).get(authority.request_id).numeric_attempt == 1
    assert len(CloudRunRepository(PRODUCT).list_for_issue(17)) == 1


def test_two_authorized_same_generation_retries_keep_distinct_numbers_without_comments(tmp_path, monkeypatch):
    s = DispatchScenario(tmp_path, monkeypatch)
    fail_projection(s, monkeypatch, "write")
    # Retained historical runs also constrain allocation after reopening stores.
    CloudRunRepository(PRODUCT).save(CloudRun(PRODUCT, 17, 7, "codex-cloud", task_id="task-retained", backend_name="codex-cloud"))
    calls = []

    def submit(prompt, **kwargs):
        calls.append(prompt)
        n = len(calls)
        assert f"issue-17-attempt-{n + 7}-codex-cloud" in prompt
        return CodexSubmissionResult(CodexSubmissionOutcome.ACCEPTED, task_id=f"task-{n}")

    monkeypatch.setattr(s.provider, "submit_task", submit)
    first = authorize(s, "request-first")
    assert s.dispatch(first).result.outcome is DispatchOutcome.REMOTE_ACCEPTED
    # A later authorized attempt follows settlement of the old publication role.
    roles = WorkflowPrBindingRepository(PRODUCT)
    previous = roles.get_active(17, WorkflowPrPurpose.IMPLEMENTATION).binding
    assert roles.retire(previous.binding_id, prepared_binding=previous, require_unpublished=True).disposition is WorkflowBindingDisposition.CONFIRMED
    later = authorize(s, "request-later")
    assert later.generation == first.generation
    assert later.attempt_id != first.attempt_id
    assert s.dispatch(later).result.outcome is DispatchOutcome.REMOTE_ACCEPTED
    assert s.dispatch(first).result.provider_reference == "task-1"
    assert s.dispatch(later).result.provider_reference == "task-2"
    assert len(calls) == 2
    journal = RetryDispatchRepository(PRODUCT)
    assert [(journal.get(a.request_id).numeric_attempt, journal.get(a.request_id).external_id) for a in (first, later)] == [(8, "task-1"), (9, "task-2")]
    assert CloudManager(PRODUCT).get_binding(17) == CloudTaskBinding("codex-cloud", "task-2", "codex-cloud")
    assert [r.attempt for r in CloudRunRepository(PRODUCT).list_for_issue(17)] == [7, 8, 9]
    assert all(not c[2].startswith("Auto-Coder Attempt:") for c in s.comments)


@pytest.mark.parametrize("effect", ["indeterminate", "raised", "definitely-not-submitted"])
def test_optional_projection_does_not_change_provider_effect_suppression(tmp_path, monkeypatch, effect):
    s = DispatchScenario(tmp_path, monkeypatch)
    authority = authorize(s, "request-effect")
    fail_projection(s, monkeypatch, "write")
    s.provider.lost = effect == "indeterminate"
    s.provider.raises = effect == "raised"
    calls = []
    if effect == "definitely-not-submitted":

        def refuse(*args, **kwargs):
            calls.append(True)
            return CodexSubmissionResult(CodexSubmissionOutcome.DEFINITELY_NOT_SUBMITTED, diagnostic="verified pre-send refusal")

        monkeypatch.setattr(s.provider, "submit_task", refuse)
    first = s.dispatch(authority)
    retained = RetryDispatchRepository(PRODUCT).get(authority.request_id)
    assert retained.numeric_attempt == 1
    assert retained.outcome == {"indeterminate": "indeterminate", "raised": "claimed", "definitely-not-submitted": "definitely-not-started"}[effect]
    assert first.result.outcome is {"indeterminate": DispatchOutcome.INDETERMINATE, "raised": DispatchOutcome.INDETERMINATE, "definitely-not-submitted": DispatchOutcome.DEFERRED}[effect]
    s.dispatch(authority)
    assert len(calls or s.provider.calls) == (2 if effect == "definitely-not-submitted" else 1)
    assert RetryDispatchRepository(PRODUCT).get(authority.request_id).creation_id == retained.creation_id
    assert RetryDispatchRepository(PRODUCT).get(authority.request_id).numeric_attempt == 1
    assert CloudManager(PRODUCT).get_binding(17) is None


@pytest.mark.parametrize("failure", ["allocation", "native-read", "fenced-read", "adoption", "authority", "ownership"])
def test_optional_projection_never_bypasses_required_authority(tmp_path, monkeypatch, failure):
    s = DispatchScenario(tmp_path, monkeypatch)
    authority = authorize(s, "request-blocked")
    fail_projection(s, monkeypatch, "write")
    if failure == "allocation":

        def unavailable(*args, **kwargs):
            raise OSError("durable allocation unavailable")

        monkeypatch.setattr(RetryDispatchRepository, "allocate_numeric_attempt", unavailable)
    elif failure in {"native-read", "fenced-read"}:
        s.site = "provider-entry" if failure == "native-read" else "fenced-revalidation"
    elif failure == "adoption":
        s.env.github.corrupt_blob = True
    elif failure == "authority":
        authority = replace(authority, generation="other-generation")
    else:

        def unreadable(*args):
            raise OSError("ownership state unavailable")

        project = issue_processor.increment_attempt

        def project_then_lose_ownership(*args, **kwargs):
            try:
                return project(*args, **kwargs)
            finally:
                monkeypatch.setattr(CloudManager, "read_bindings_strict", unreadable)

        monkeypatch.setattr(issue_processor, "increment_attempt", project_then_lose_ownership)
    result = s.dispatch(authority)
    assert result.result.outcome is (DispatchOutcome.DEFERRED if failure in {"authority", "adoption"} else DispatchOutcome.INDETERMINATE)
    assert s.provider.calls == []
    assert CloudRunRepository(PRODUCT).list_for_issue(17) == []
    retained = RetryDispatchRepository(PRODUCT).get(authority.request_id)
    assert retained is None or retained.external_id is None
