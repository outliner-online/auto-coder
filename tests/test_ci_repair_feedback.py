"""Current CI evidence reaches the native Codex journal and dashboard."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from auto_coder import pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_observation import CheckExecutionIdentity, CheckObservation, CIConclusion, CIObservationSnapshot, ObservationAvailability, ObservationRequest, ObservationSubject, WorkflowExecutionIdentity, WorkflowObservation
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.ci_repair_feedback import build_ci_repair_feedback
from auto_coder.codex_cloud_client import CodexCloudClient, _codex_followup_state_path, _load_pending_followups
from auto_coder.codex_wham_client import FollowUpDeliveryOutcome, FollowUpDeliveryResult, WhamTask, WhamTurn
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.execution_trace import Outcome, TraceCollector, get_trace_collector
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from tests.test_ci_cancelled_timeout_evidence import TimeoutRepairAPI
from tests.test_dashboard_observability import _mounted_detail
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO, TASK

pytestmark = pytest.mark.pr_repair_contract


@pytest.fixture(autouse=True)
def isolated_ci_feedback_runtime(tmp_path, monkeypatch):
    """Keep controller runtime overrides from sharing durable test ownership."""
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))


@dataclass
class NativeCITransport:
    """Control external REST facts without replacing either production CI reader."""

    head_sha: str = HEAD
    failure_attempt: int = 1
    failure_check_id: int = 701
    has_failure: bool = True
    failure_name: str = "Independent failing test"
    reverse_order: bool = False
    reads: list[str] = field(default_factory=list)

    @property
    def actions(self) -> NativeCITransport:
        return self

    @property
    def checks(self) -> NativeCITransport:
        return self

    def list_workflow_runs_for_repo(self, owner: str, repo: str, **query: object) -> dict:
        assert (owner, repo, query["head_sha"]) == ("owner", "repo", self.head_sha)
        assert query["page"] == 1
        self.reads.append("workflows")
        runs = [
            {"id": 400, "workflow_id": 91, "run_attempt": 5, "head_sha": self.head_sha, "status": "completed", "conclusion": "cancelled", "name": "Interrupted source tests", "path": ".github/workflows/source.yml"},
        ]
        if self.has_failure:
            runs.append({"id": 300, "workflow_id": 90, "run_attempt": self.failure_attempt, "head_sha": self.head_sha, "status": "completed", "conclusion": "failure", "name": self.failure_name, "path": ".github/workflows/tests.yml"})
        return {"workflow_runs": list(reversed(runs)) if self.reverse_order else runs}

    def list_for_ref(self, owner: str, repo: str, **query: object) -> dict:
        assert (owner, repo, query["ref"]) == ("owner", "repo", self.head_sha)
        assert query["page"] == 1
        self.reads.append("checks")
        checks = [{"id": 702, "app": {"id": 15368}, "head_sha": self.head_sha, "status": "completed", "conclusion": "cancelled", "name": "Interrupted tables shard"}]
        if self.has_failure:
            checks.append({"id": self.failure_check_id, "app": {"id": 15368}, "head_sha": self.head_sha, "status": "completed", "conclusion": "failure", "name": self.failure_name})
        return {"check_runs": list(reversed(checks)) if self.reverse_order else checks}


@dataclass
class NativeCIRepairHarness:
    github: MagicMock
    wham: MagicMock
    api: NativeCITransport
    factory_calls: list[tuple[str, str, dict[str, str]]]
    clients: list[CodexCloudClient]
    incarnation: str

    @property
    def journal(self) -> Path:
        return _codex_followup_state_path(REPO)

    def submit(self, stale_name: str = "Stale caller-only failure") -> pr_processor.CodexCloudFeedbackResult:
        data = deepcopy(self.github.get_pull_request_metadata_strict.return_value)
        stale = [{"name": stale_name, "conclusion": "failure", "run_id": 999999, "job_id": 888888}]
        return pr_processor._send_codex_cloud_error_feedback(REPO, data, stale, AutomationConfig(), self.github)

    def operations(self):
        return CodexWorkAccounting(ImplementationSlotRepository(REPO, 1)).snapshot(ImplementationOwner("issue", 9), self.incarnation).operations


@pytest.fixture
def native_ci_repair(ordinary, monkeypatch) -> NativeCIRepairHarness:
    _run, _old, _new, wham, github, incarnation = ordinary
    wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200)
    wham.get_task.return_value = WhamTask(id=TASK, status="completed", latest_turn_status="completed", current_assistant_turn=WhamTurn(id=TASK + "~assttrn_1", role="assistant", status="completed"))
    github.token = "controlled-github-token"
    github.authority_key_for.return_value = "fixture-controller-authority"
    api = NativeCITransport()
    factory_calls: list[tuple[str, str, dict[str, str]]] = []

    def get_native_ci_client(token: str, *, subsystem: str, extra_headers: dict[str, str]) -> NativeCITransport:
        factory_calls.append((token, subsystem, extra_headers))
        return api

    monkeypatch.setattr("auto_coder.ci_repair_authority.get_ghapi_client", get_native_ci_client)
    clients: list[CodexCloudClient] = []
    initialize = CodexCloudClient.__init__

    def capture_client(client, *args, **kwargs):
        initialize(client, *args, **kwargs)
        clients.append(client)

    monkeypatch.setattr(CodexCloudClient, "__init__", capture_client)
    return NativeCIRepairHarness(github, wham, api, factory_calls, clients, incarnation)


@pytest.fixture
def scoped_ci_receipts(native_ci_repair, monkeypatch):
    """Exercise real adopted receipts while forbidding legacy authentication."""
    from auto_coder import managed_implementation_handoff
    from auto_coder.util.gh_cache import GitHubClient

    def legacy_client():
        pytest.fail("Ordinary CI repair must retain its repository-scoped client")

    monkeypatch.setattr(GitHubClient, "get_instance", staticmethod(legacy_client))
    receipt = managed_implementation_handoff.require_cloud_issue_receipt
    with patch.object(managed_implementation_handoff, "require_cloud_issue_receipt", wraps=receipt) as checks:
        yield native_ci_repair, checks, receipt


def test_ordinary_ci_repair_retains_scoped_client_through_both_receipt_checks(scoped_ci_receipts):
    harness, checks, _receipt = scoped_ci_receipts
    result = harness.submit()

    assert result.delivered, result.actions
    # Attribution checks first, then fence creation and its retained pre-send check.
    assert checks.call_count == 3
    attribution, first, immediate = checks.call_args_list
    assert attribution.args[1] is harness.github
    assert first.args == immediate.args
    run, github = first.args
    assert github is harness.github
    assert (run.repo_name, run.issue_number, run.task_id) == (REPO, 9, TASK)
    harness.wham.send_follow_up.assert_called_once()
    assert harness.wham.send_follow_up.call_args.kwargs["task_id"] == TASK
    retained = harness.journal.read_bytes()
    operations = harness.operations()
    followups = [operation for operation in operations if operation.kind == "follow-up"]
    assert len(followups) == 1
    assert followups[0].task_id == TASK
    assert followups[0].accepted is True

    assert harness.submit().delivered
    harness.wham.send_follow_up.assert_called_once()
    assert checks.call_count == 4  # Replay revalidates attribution without another send.
    assert checks.call_args.args[1] is harness.github
    assert harness.journal.read_bytes() == retained
    assert harness.operations() == operations


@pytest.mark.parametrize("refusal_at", [2, 3])
def test_ordinary_ci_repair_receipt_mismatch_refuses_before_transport(scoped_ci_receipts, refusal_at):
    harness, checks, receipt = scoped_ci_receipts
    operations = harness.operations()
    observed = []

    def check(run, github):
        assert github is harness.github
        observed.append(run)
        # A changed retained adoption must fail even at the last pre-send read.
        current = replace(run, adoption_id="revoked-adoption") if len(observed) == refusal_at else run
        return receipt(current, github)

    checks.side_effect = check
    result = harness.submit()

    assert not result.delivered
    assert checks.call_count == refusal_at
    harness.wham.send_follow_up.assert_not_called()
    assert not harness.journal.exists()
    if refusal_at == 2:
        assert harness.operations() == operations
    else:
        # Fence creation reconstructs the existing submission before rechecking.
        reconstructed = harness.operations()
        assert len(reconstructed) == 1
        submission = reconstructed[0]
        assert (submission.kind, submission.source_request_id, submission.task_id) == ("submission", "launch-9", TASK)
        assert submission.accepted is True
    harness.github.add_comment_to_pr.assert_not_called()


@pytest.mark.parametrize("change", ["attempt", "check"])
def test_changed_current_ci_failure_delivers_new_native_request_on_same_head(native_ci_repair, change):
    harness = native_ci_repair
    assert harness.submit().delivered
    initial = _load_pending_followups(harness.journal)
    assert len(initial) == 1
    first = next(iter(initial.values()))

    if change == "attempt":
        harness.api.failure_attempt = 2
    else:
        harness.api.failure_check_id = 703
    assert harness.submit().delivered

    assert harness.wham.send_follow_up.call_count == 2
    records = _load_pending_followups(harness.journal)
    assert len(records) == 2
    assert all(records[key] == record for key, record in initial.items())
    assert len({record.logical_identity for record in records.values()}) == 2
    assert all(re.fullmatch(r"ci-repair:[0-9a-f]{64}", record.logical_identity) for record in records.values())
    assert all(record.status == FollowUpDeliveryOutcome.DELIVERED.value and record.repair_head_sha == HEAD for record in records.values())
    assert len(harness.clients) == 2 and harness.clients[0] is not harness.clients[1]
    assert first in records.values()
    assert harness.api.reads == ["workflows", "checks"] * 2
    assert harness.factory_calls == [
        ("controlled-github-token", "github-ci-observer", {"Cache-Control": "no-cache"}),
        ("controlled-github-token", "github-ci-observer", {"Cache-Control": "no-cache"}),
    ]


def test_equivalent_ci_evidence_after_client_restart_reuses_native_receipt(native_ci_repair):
    harness = native_ci_repair
    assert harness.submit().delivered
    retained = harness.journal.read_bytes()
    operations = harness.operations()
    harness.api.reverse_order = True
    harness.api.failure_name = "Renamed failure with identical native identity"

    assert harness.submit("Different stale diagnostic").delivered
    assert harness.submit().delivered

    harness.wham.send_follow_up.assert_called_once()
    assert harness.journal.read_bytes() == retained
    assert harness.operations() == operations
    assert len(harness.clients) == 3 and len({id(client) for client in harness.clients}) == 3
    assert harness.api.reads == ["workflows", "checks"] * 3


def test_native_prompt_contains_current_failures_and_diagnostic_cancellation(native_ci_repair):
    harness = native_ci_repair
    assert harness.submit().delivered

    prompt = harness.wham.send_follow_up.call_args.kwargs["prompt"]
    assert "workflow:90:run:300:attempt:1" in prompt
    assert "check:15368:701" in prompt
    assert "Independent failing test" in prompt
    assert ".github/workflows/tests.yml" in prompt
    assert "workflow:91:run:400:attempt:5" in prompt
    assert "Interrupted tables shard" in prompt
    assert "cancelled" in prompt and "diagnostic" in prompt.lower()
    assert "Stale caller-only failure" not in prompt
    assert "999999" not in prompt and "888888" not in prompt
    assert HEAD in prompt
    assert "Do not create a new pull request." in prompt


def test_cancelled_ci_alone_cannot_create_a_native_repair_request(native_ci_repair):
    harness = native_ci_repair
    harness.api.has_failure = False
    operations = harness.operations()
    result = harness.submit()

    assert not result.delivered and result.deferred
    assert any("no current terminal failure" in action for action in result.actions)
    harness.wham.send_follow_up.assert_not_called()
    assert not harness.journal.exists()
    assert harness.operations() == operations
    harness.github.add_comment_to_pr.assert_not_called()


def test_cancelled_job_timeout_reaches_native_followup_and_mounted_detail(native_ci_repair, monkeypatch):
    class FeedbackTimeoutAPI(TimeoutRepairAPI):
        def __init__(self):
            super().__init__()
            self.pr["number"] = PR
            self.run["pull_requests"][0]["number"] = PR

        def __call__(self, path, *, verb, query=None):
            if path == f"/repos/{REPO}/pulls/{PR}":
                assert verb == "GET"
                self.requests.append(path)
                return deepcopy(self.pr)
            return super().__call__(path, verb=verb, query=query)

    harness = native_ci_repair
    api = FeedbackTimeoutAPI()
    monkeypatch.setattr("auto_coder.ci_repair_authority.get_ghapi_client", lambda _token, **_kwargs: api)
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
        result = harness.submit()
    assert result.delivered, result.actions
    harness.wham.send_follow_up.assert_called_once()
    records = _load_pending_followups(harness.journal)
    assert len(records) == 1
    record = next(iter(records.values()))
    assert (record.status, record.repair_pr_number, record.repair_head_sha) == (FollowUpDeliveryOutcome.DELIVERED.value, PR, HEAD)
    assert re.fullmatch(r"ci-repair:[0-9a-f]{64}", record.logical_identity)
    assert f"/repos/{REPO}/check-runs/101/annotations" in api.requests
    assert f"/repos/{REPO}/actions/runs/300/attempts/1/jobs" in api.requests
    prompt = harness.wham.send_follow_up.call_args.kwargs["prompt"]
    assert '"repair_reason": "GitHub job exceeded maximum execution time (1800 seconds)"' in prompt
    assert '"run_id": "300"' in prompt
    assert '"attempt": 1' in prompt
    assert '"job_id": 1' in prompt
    assert '"conclusion": "cancelled"' in prompt
    assert '"repair_trigger": true' in prompt
    assert "check:15368:101" in prompt
    assert "Stale caller-only failure" not in prompt
    assert HEAD in prompt

    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    events = [event for event in snapshot.events if (event.facts or {}).get("ci_request_identity") == record.logical_identity]
    assert len(events) == 1
    event = events[0]
    assert event.outcome == Outcome.ACCEPTED_HANDOFF.value
    assert event.facts["head_sha"] == HEAD
    assert event.facts["ci_failure_identities"] == ["check:15368:101"]
    assert event.facts["ci_success"] is False
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", PR)
    assert "CI repair delivery" in diagram
    rendered = "\n".join(str(call.kwargs.get("rows", [])) for call in ui.table.call_args_list)
    assert record.logical_identity in rendered
    assert "check:15368:101" in rendered
    assert HEAD in rendered
    harness.github.merge_pull_request.assert_not_called()


def test_new_ci_failure_identity_cannot_bypass_unknown_native_work(native_ci_repair):
    harness = native_ci_repair
    harness.wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE, 502)
    assert not harness.submit().delivered
    retained = harness.journal.read_bytes()
    operations = harness.operations()
    harness.api.failure_attempt = 2
    harness.wham.send_follow_up.return_value = FollowUpDeliveryResult(FollowUpDeliveryOutcome.DELIVERED, 200)

    result = harness.submit()

    assert not result.delivered
    harness.wham.send_follow_up.assert_called_once()
    assert harness.journal.read_bytes() == retained
    assert harness.operations() == operations


def test_current_ci_request_identity_reaches_mounted_detail(native_ci_repair, monkeypatch):
    harness = native_ci_repair
    monkeypatch.setattr(TraceCollector, "_instance", None)
    collector = get_trace_collector()
    with collector.start_execution(REPO, "pr", PR, origin="durable-invalidation-worker"):
        assert harness.submit().delivered
    record = next(iter(_load_pending_followups(harness.journal).values()))
    snapshot = collector.get_snapshot(repository=REPO, item_type="pr", item_number=PR)
    events = [event for event in snapshot.events if (event.facts or {}).get("ci_request_identity") == record.logical_identity]
    assert len(events) == 1
    event = events[0]
    assert event.outcome == Outcome.ACCEPTED_HANDOFF.value
    assert event.facts["head_sha"] == HEAD
    assert set(event.facts["ci_failure_identities"]) == {"workflow:90:run:300:attempt:1", "check:15368:701"}
    assert event.facts["ci_success"] is False
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", PR)
    assert "CI repair delivery" in diagram
    rendered = "\n".join(str(call.kwargs.get("rows", [])) for call in ui.table.call_args_list)
    assert record.logical_identity in rendered
    assert "workflow:90:run:300:attempt:1" in rendered
    assert HEAD in rendered
    assert not any(event.stage_id in {"pr.merge-delivery", "pr.cleanup"} for event in snapshot.events)


def test_feedback_excludes_superseded_attempts_and_unavailable_diagnostics():
    snapshot = CIObservationSnapshot(
        ObservationSubject("https://api.github.com", REPO, PR, HEAD),
        ObservationRequest("github-actions", "checks+workflows"),
        "current-cycle",
        0,
        ObservationAvailability.KNOWN,
        (
            WorkflowObservation(WorkflowExecutionIdentity("90", "300", 1), CIConclusion.FAILURE, "Superseded attempt"),
            WorkflowObservation(WorkflowExecutionIdentity("90", "300", 2), CIConclusion.FAILURE, "Current failure"),
            WorkflowObservation(WorkflowExecutionIdentity("91", "400", 5), CIConclusion.CANCELLED, "Interrupted current run"),
        ),
        diagnostic_facts=(CheckObservation(CheckExecutionIdentity("15368", "999"), CIConclusion.FAILURE, "Unavailable old diagnostic"),),
    )
    evidence = json.loads(build_ci_repair_feedback(CIRepairAuthority(True, "current exact-head CI failure", HEAD, snapshot)).evidence_json)

    assert evidence["failure_identities"] == ["workflow:90:run:300:attempt:2"]
    assert {fact["identity"] for fact in evidence["facts"]} == {"workflow:90:run:300:attempt:2", "workflow:91:run:400:attempt:5"}
    assert next(fact for fact in evidence["facts"] if fact["conclusion"] == "cancelled")["repair_trigger"] is False
    assert "Superseded attempt" not in json.dumps(evidence)
    assert "Unavailable old diagnostic" not in json.dumps(evidence)


def test_diagnostic_bounds_preserve_complete_failure_identity():
    snapshot = CIObservationSnapshot(
        ObservationSubject("https://api.github.com", REPO, PR, HEAD),
        ObservationRequest("github-actions", "checks+workflows"),
        "large-cycle",
        0,
        ObservationAvailability.KNOWN,
        tuple(CheckObservation(CheckExecutionIdentity("15368", str(1000 + index)), CIConclusion.TIMED_OUT, "x" * 300) for index in range(66)),
    )
    feedback = build_ci_repair_feedback(CIRepairAuthority(True, "current exact-head CI failure", HEAD, snapshot))
    evidence = json.loads(feedback.evidence_json)

    assert len(evidence["failure_identities"]) == 66
    assert len(evidence["facts"]) == 64
    assert evidence["omitted_diagnostic_fact_count"] == 2
    assert all(len(fact["display_name"]) == 256 for fact in evidence["facts"])
    assert all(fact["conclusion"] == "timed_out" and fact["repair_trigger"] is True for fact in evidence["facts"])
    assert re.fullmatch(r"ci-repair:[0-9a-f]{64}", feedback.logical_identity)
