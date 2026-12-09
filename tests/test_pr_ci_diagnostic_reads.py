"""Ordinary PR entry uses decision evidence for diagnostics, over governed HTTP."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.automation_config import AutomationConfig, PRProcessingOutcome
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.util.gh_cache import GitHubClient
from tests.pr_automation_fakes import install_pr_history
from tests.test_controller_ci_observation_renewal import _ObservationProvider, _workflow


@dataclass
class OrdinaryCIState:
    pr: dict = field(default_factory=dict)
    sent: list[httpx.Request] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    ci_cycles: int = 0
    metadata_reads: int = 0
    unavailable: bool = False
    advance: bool = False
    stop: bool = False


@pytest.fixture
def ordinary_ci(tmp_path, monkeypatch):
    # Retain the production request governor, HTTP client, observer, PR safety
    # refreshes, deployment policy and progress selector. Only the wire is fake.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.db"))
    provider = _ObservationProvider("controller")
    provider.identity_for = lambda _: ControllerIdentity("controller[bot]", app_id=17, account_id=700)
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    initial_head = "a" * 40
    pr = {
        "number": 7,
        "state": "open",
        "title": "Ordinary change",
        "body": "<!-- auto-coder:local -->",
        "changed_files": 1,
        "labels": [],
        "user": {"login": "human", "type": "User"},
        "head": {"sha": initial_head, "ref": "topic", "repo": {"full_name": "owner/repo"}},
        "base": {"sha": "c" * 40, "ref": "main", "repo": {"full_name": "owner/repo"}},
        "mergeable": True,
    }
    state = OrdinaryCIState(pr=pr)
    install_pr_history(client, lambda *_: state.pr["head"]["sha"])
    monkeypatch.setattr(client, "get_pr_review_threads_strict", lambda *a, **k: [])
    trace = MagicMock()
    collector = MagicMock()

    def wire(_transport, request):
        state.sent.append(request)
        assert request.url.host == "api.github.com"
        assert request.method == "GET", "No GitHub effect is permitted"
        assert request.headers["Authorization"] == f"Bearer controller-credential-{len(provider.requests) - 1}"
        path = request.url.path
        if path == "/repos/owner/repo/pulls/7":
            state.metadata_reads += 1
            if state.advance and state.metadata_reads == 3:
                # The handler's strict refresh sees a new head, after ordinary
                # ingress and fix routing saw the original metadata.
                state.pr["head"]["sha"] = "b" * 40
            return httpx.Response(200, json=deepcopy(state.pr), headers={"Cache-Control": "no-store"})
        if path == "/repos/owner/repo/actions/runs":
            state.ci_cycles += 1
            head = request.url.params["head_sha"]
            if state.unavailable and state.ci_cycles >= 2:
                return httpx.Response(403, json={"message": "Resource not accessible by integration"})
            run = _workflow(30, head)
            run.update(status="in_progress", conclusion=None)
            return httpx.Response(200, json={"workflow_runs": [run]}, headers={"Cache-Control": "no-store"})
        if path.endswith("/check-runs"):
            head = path.split("/")[-2]
            return httpx.Response(200, json={"check_runs": [{"id": 40, "app": {"id": 15368}, "head_sha": head, "name": "tests", "status": "in_progress", "conclusion": None}]}, headers={"Cache-Control": "no-store"})
        state.unexpected.append(str(request.url))
        raise AssertionError(f"Unexpected GitHub read: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
    monkeypatch.setattr(GitHubClient, "get_instance", lambda: client)
    monkeypatch.setattr(pr_processor, "get_trace_logger", lambda: trace)
    monkeypatch.setattr("auto_coder.util.github_action.get_trace_collector", lambda: collector)
    # Unrelated attribution/projection and adjudication have no work in this
    # known ordinary PR. Keep the real entry-to-handler call chain intact.
    for name in ("_link_codex_cloud_pr_to_issue", "_link_supported_provider_pr_to_issue"):
        monkeypatch.setattr(pr_processor, name, lambda *a, **k: None)
    monkeypatch.setattr(pr_processor, "_close_empty_pr", lambda *a, **k: SimpleNamespace(closed=False))
    monkeypatch.setattr(pr_processor, "_apply_review_adjudication_effects", lambda *a: (pr_processor.PRActionList(), False))

    def mergeability(*args):
        # This boundary lies after the independent deployment-policy read and
        # before the authoritative ordinary decision read.
        if state.stop:
            raise RuntimeError("controlled pre-decision stop")
        return {"mergeable": True, "merge_state_status": "CLEAN"}

    monkeypatch.setattr(pr_processor, "_get_mergeable_state", mergeability)
    effects = []

    def forbidden(*a, **k):
        effects.append("effect")
        raise AssertionError("Pending/unavailable CI must not authorize work")

    for name in (
        "_coordinate_pr_review",
        "_merge_pr",
        "_start_mergeability_remediation",
        "_fix_pr_issues_with_testing",
        "_offer_selected_local_pr_repair",
        "_dispatch_codex_ci_failure_repair",
        "_dispatch_local_ci_failure_repair",
    ):
        monkeypatch.setattr(pr_processor, name, forbidden)
    return state, client, trace, collector, effects


@pytest.mark.parametrize("control", ["pending", "changed-head", "unavailable"])
def test_ordinary_pending_ci_has_only_required_wire_cycles(ordinary_ci, control):
    state, client, trace, collector, effects = ordinary_ci
    initial = deepcopy(state.pr)
    state.advance = control == "changed-head"
    state.unavailable = control == "unavailable"
    result = pr_processor.process_pull_request(client, AutomationConfig(), "owner/repo", initial)
    expected_outcome = PRProcessingOutcome.FAILED if state.unavailable else PRProcessingOutcome.DEFERRED
    assert result.outcome is expected_outcome, result.actions_taken
    assert effects == []
    assert state.unexpected == []
    assert all(request.method == "GET" for request in state.sent)
    ci_requests = [request for request in state.sent if request.url.path.endswith(("/actions/runs", "/check-runs"))]
    # Count real sends by endpoint, exact query representation and path. The
    # independent deployment-policy read is deliberately still counted.
    counts = Counter((request.method, request.url.path, tuple(sorted(request.url.params.items())), request.headers.get("Accept"), request.headers.get("Cache-Control")) for request in ci_requests)
    assert state.ci_cycles == 2, counts
    head = "b" * 40 if state.advance else "a" * 40
    assert [request.url.params["head_sha"] for request in ci_requests if request.url.path.endswith("/actions/runs")] == [head, head]
    check_heads = [head] if state.unavailable else [head, head]
    assert [request.url.path for request in ci_requests if request.url.path.endswith("/check-runs")] == [f"/repos/owner/repo/commits/{sha}/check-runs" for sha in check_heads]
    assert sum(counts.values()) == (3 if state.unavailable else 4)
    expected = Counter()
    for sha in (head, head):
        expected[("GET", "/repos/owner/repo/actions/runs", (("head_sha", sha), ("page", "1"), ("per_page", "100")), "application/vnd.github.v3+json", "no-cache")] += 1
    for sha in check_heads:
        expected[("GET", f"/repos/owner/repo/commits/{sha}/check-runs", (("page", "1"), ("per_page", "100")), "application/vnd.github.v3+json", "no-cache")] += 1
    assert counts == expected
    observations = [call.kwargs for call in collector.record_event.call_args_list if call.kwargs.get("stage_id") == "pr.ci-observation"]
    assert len(observations) == 2
    assert observations[-1]["facts"]["examined_head"] == head
    assert observations[-1]["facts"]["availability"] == ("unavailable" if state.unavailable else "known")
    assert observations[-1]["outcome"].value == ("unknown" if state.unavailable else "deferred")
    ci_logs = [call for call in trace.log.call_args_list if call.args[0] == "CI Status"]
    assert len(ci_logs) == 1
    assert ci_logs[0].kwargs["details"] == {"success": False, "in_progress": not state.unavailable}
    assert any(("Could not determine CI status" if state.unavailable else "checks are still in progress") in action for action in result.actions_taken)


def test_stop_before_decision_does_not_report_current_ci_status(ordinary_ci):
    state, client, trace, collector, effects = ordinary_ci
    state.stop = True
    result = pr_processor.process_pull_request(client, AutomationConfig(), "owner/repo", deepcopy(state.pr))
    assert result.outcome is PRProcessingOutcome.FAILED
    assert "controlled pre-decision stop" in result.error
    assert state.ci_cycles == 1  # Independent deployment policy only.
    assert not [call for call in trace.log.call_args_list if call.args[0] == "CI Status"]
    assert effects == []
    assert state.unexpected == []
