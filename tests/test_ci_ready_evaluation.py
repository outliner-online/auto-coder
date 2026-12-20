"""Governed HTTP evidence for the optional worker decision in #3326."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_ready import ReadyBatch, ReadyTarget
from auto_coder.ci_ready_evaluation import ReadinessEvaluation, completion_from_delivery
from auto_coder.github_ci_observer import ci_read_phase, end_ci_read_phase
from auto_coder.pr_progress_policy import CIEvidenceState, ProgressPhase, PRProgressInputs, PRProgressScope, select_pr_progress
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_action import _check_github_actions_status
from tests.test_controller_ci_observation_renewal import _ObservationProvider, _workflow

REPO = "owner/repo"
HEAD = "a" * 40
PR = {"number": 7, "state": "open", "merged": False, "head": {"sha": HEAD}, "base": {"ref": "main", "repo": {"full_name": REPO}}, "mergeable": True, "mergeable_state": "clean"}
CHECK = {"id": 40, "app": {"id": 15368, "slug": "github-actions"}, "name": "tests", "head_sha": HEAD, "status": "completed", "conclusion": "success", "details_url": f"https://github.com/{REPO}/actions/runs/30/job/23"}
STATUS = {"id": 81, "context": "external", "state": "success"}
BRANCH = {"name": "main", "protected": True, "protection": {"required_status_checks": {"checks": [{"context": "tests", "app_id": 15368}], "contexts": ["tests"]}}}
JOB = {"id": 23, "run_id": 30, "run_attempt": 1, "name": "tests", "status": "completed", "conclusion": "success", "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/40"}


@dataclass
class NativeCI:
    pr: dict = field(default_factory=lambda: deepcopy(PR))
    checks: list = field(default_factory=lambda: [deepcopy(CHECK)])
    runs: list = field(default_factory=lambda: [_workflow(30, HEAD)])
    branch: dict = field(default_factory=lambda: deepcopy(BRANCH))
    statuses: list = field(default_factory=list)
    rules: list = field(default_factory=list)
    sent: list = field(default_factory=list)
    deny: tuple | None = None
    status_state: str | None = None
    partial: str | None = None

    def respond(self, request):
        page = int(request.url.params.get("page", 1))
        route = request.url.path.removeprefix(f"/repos/{REPO}/")
        self.sent.append((route, page))
        if (route, page) == self.deny:
            return httpx.Response(403, json={"message": "Unavailable"})
        if route.startswith("pulls/"):
            result = self.pr
        elif route == "branches/main":
            result = self.branch
        else:
            start = (page - 1) * 100
            assert request.url.params["per_page"] == "100"
            if route == "rules/branches/main":
                result = self.rules[start : start + 100]
            elif route == "actions/runs":
                result = {"workflow_runs": self.runs[start : start + 100], "total_count": len(self.runs)}
            elif route == f"commits/{HEAD}/check-runs":
                result = {"check_runs": self.checks[start : start + 100], "total_count": len(self.checks) + int(self.partial == "checks")}
            elif route == f"commits/{HEAD}/status":
                result = {"statuses": self.statuses[start : start + 100], "sha": HEAD, "total_count": len(self.statuses) + int(self.partial == "statuses"), "state": self.status_state or ("success" if self.statuses else "pending")}
            else:
                raise AssertionError(f"Unexpected wire request {request.url}")
        return httpx.Response(200, json=result, headers={"Cache-Control": "no-store"})


@pytest.fixture
def ready_wire(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AUTO_CODER_CI_READY_ENABLED", "1")
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    provider = _ObservationProvider("controller")
    client = GitHubClient(auth_provider=provider, repository=REPO)
    wire = NativeCI()
    unexpected = []

    def send(_transport, request):
        try:
            assert request.method == "GET"
            assert request.url.host == "api.github.com"
            assert request.headers["Authorization"] == f"Bearer controller-credential-{len(provider.requests) - 1}"
            return wire.respond(request)
        except Exception as exc:
            unexpected.append(str(exc))
            raise

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    yield client, wire
    assert not unexpected


def evaluate(client, *, source="check_run", operation=None, current=lambda _: True, number=7):
    target = ReadyTarget(REPO, number, HEAD, "main")
    completion = completion_from_delivery(REPO, "delivery", source, "completed", operation or CHECK)
    batch = ReadyBatch(target, 3, "observation", (completion,) if completion else ())
    evaluator = ReadinessEvaluation(batch, current)
    checks = _check_github_actions_status(REPO, {**PR, "number": number}, AutomationConfig(), client)
    progress = select_pr_progress(PRProgressInputs(PRProgressScope(REPO, number, HEAD), ProgressPhase.IN_HANDLER, checks.observation, True, False, ci_success=checks.success, ci_pending=checks.in_progress))
    return evaluator, progress, checks.observation, evaluator.decide(client, progress, checks.observation)


INVENTORY = [("actions/runs", 1), (f"commits/{HEAD}/check-runs", 1)]
BRANCH_READS = [("branches/main", 1), ("rules/branches/main", 1), (f"commits/{HEAD}/status", 1)]


@pytest.mark.parametrize("conclusion", ["success", "neutral", "skipped"])
def test_required_completion_uses_only_missing_reads_and_reuses_same_verdict(ready_wire, conclusion):
    client, wire = ready_wire
    wire.checks[0]["conclusion"] = conclusion
    with ci_read_phase():
        evaluation, progress, snapshot, verdict = evaluate(client, operation=wire.checks[0])
        assert verdict and verdict.batch.target == ReadyTarget(REPO, 7, HEAD, "main")
        assert verdict.completion.operation == 40 and verdict.completion.publisher == 15368 and verdict.batch.generation == 3
        assert datetime.fromisoformat(verdict.verified_at).tzinfo is not None
        assert evaluation.decide(client, progress, snapshot) is verdict
        end_ci_read_phase("new observation")
        assert evaluation.decide(client, progress, snapshot) is None
    assert evaluation.decide(client, progress, snapshot) is None
    assert wire.sent == INVENTORY + BRANCH_READS + [("pulls/7", 1)]


@pytest.mark.parametrize("problem", ["new-attempt", "partial-checks", "pending", "empty", "wrong-webhook-app", "stale-check", "not-completed", "unrelated-job", "ambiguous-id"])
def test_ineligible_or_uncorrelated_input_does_not_spend_any_branch_request(ready_wire, problem):
    client, wire = ready_wire
    operation = deepcopy(CHECK)
    source = "check_run"
    if problem == "new-attempt":
        wire.runs.append({**wire.runs[0], "run_attempt": 2, "status": "in_progress", "conclusion": None})
    elif problem == "partial-checks":
        wire.partial = "checks"
    elif problem == "pending":
        wire.checks[0].update(status="queued", conclusion=None)
    elif problem == "empty":
        wire.runs, wire.checks = [], []
    elif problem == "wrong-webhook-app":
        operation["app"]["id"] = 123
    elif problem == "stale-check":
        operation["id"] = 903
    elif problem == "not-completed":
        wire.checks[0].pop("status")
    elif problem == "unrelated-job":
        source, operation = "workflow_job", {**JOB, "id": 24}
    else:
        wire.checks.append(deepcopy(CHECK))
    _, _, _, verdict = evaluate(client, source=source, operation=operation)
    assert verdict is None
    assert wire.sent == INVENTORY


@pytest.mark.parametrize("problem", ["unrelated", "different-app", "no-required", "unprotected", "failing-status", "combined-failure", "missing-integration", "duplicate-status", "workflow-gate", "missing-rule-page", "missing-status-page", "ambiguous-check", "qualified-status"])
def test_required_policy_failure_never_changes_ordinary_decision(ready_wire, problem):
    client, wire = ready_wire
    checks = wire.branch["protection"]["required_status_checks"]
    if problem == "unrelated":
        checks["checks"] = [{"context": "absent", "app_id": 37}]
    elif problem == "different-app":
        checks["checks"][0]["app_id"] = 9
    elif problem == "no-required":
        checks.update(checks=[], contexts=[])
    elif problem == "unprotected":
        wire.branch["protected"] = False
    elif problem == "failing-status":
        wire.statuses.append({"context": "TESTS", "state": "failure"})
    elif problem == "combined-failure":
        wire.status_state = "failure"
    elif problem == "missing-integration":
        wire.rules.append({"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "tests", "integration_id": 4}]}})
    elif problem == "duplicate-status":
        wire.statuses = [STATUS, {**STATUS, "context": "EXTERNAL"}]
    elif problem == "workflow-gate":
        wire.rules.append({"type": "workflows"})
        wire.pr["mergeable_state"] = "blocked"
    elif problem == "missing-rule-page":
        wire.rules = [{"type": "pull_request"}] * 100
        wire.deny = ("rules/branches/main", 2)
    elif problem == "missing-status-page":
        wire.statuses = [{"context": f"context-{i}", "state": "success"} for i in range(100)]
        wire.partial = "statuses"
    elif problem == "ambiguous-check":
        wire.checks.append({**CHECK, "id": 3})
    else:
        wire.statuses = [STATUS]
        checks["checks"].append({"context": "external", "app_id": 37})
    evaluator, progress, snapshot, verdict = evaluate(client)
    assert progress.ci_state is CIEvidenceState.PASSING
    assert verdict is None
    previous = wire.sent.copy()
    assert evaluator.decide(client, progress, snapshot) is None
    assert wire.sent == previous
    assert all(count == 1 for count in Counter(wire.sent).values())
    if problem == "missing-rule-page":
        assert wire.sent[-1] == wire.deny
    if problem == "missing-status-page":
        assert wire.sent[-1] == (f"commits/{HEAD}/status", 2)


def test_commit_status_id_and_all_pages_required_with_shared_strict_read(ready_wire):
    client, wire = ready_wire
    wire.rules = [{"type": "pull_request"}] * 99 + [{"type": "workflows"}, {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "EXTERNAL"}]}}]
    wire.statuses = [{"context": f"legacy-{i}", "state": "success", "id": 1000 + i} for i in range(100)] + [STATUS]
    _, _, _, verdict = evaluate(client, source="status", operation=STATUS)
    assert verdict and verdict.completion.kind == "status"
    assert wire.sent == INVENTORY + BRANCH_READS[:2] + [("rules/branches/main", 2), (f"commits/{HEAD}/status", 1), (f"commits/{HEAD}/status", 2), ("pulls/7", 1)]
    assert evaluate(client, source="status", operation={**STATUS, "id": 79})[-1] is None


def test_native_job_requires_exact_check_url_and_attempt_without_retrieval_hint(ready_wire):
    client, wire = ready_wire
    _, _, snapshot, verdict = evaluate(client, source="workflow_job", operation=JOB)
    assert not snapshot.retrieval_executions
    assert verdict and verdict.completion.job_id == 23
    wire.runs[0]["run_attempt"] = 2
    assert evaluate(client, source="workflow_job", operation=JOB)[-1] is None
    assert evaluate(client, source="workflow_job", operation={**JOB, "run_attempt": 2, "check_run_url": JOB["check_run_url"].replace(REPO, "other/repo")})[-1] is None


@pytest.mark.parametrize("change", ["head", "base", "repository", "closed", "merged"])
def test_reject_changed_final_target(ready_wire, change):
    client, wire = ready_wire
    if change == "head":
        wire.pr["head"]["sha"] = "b" * 40
    elif change == "base":
        wire.pr["base"]["ref"] = "release"
    elif change == "repository":
        wire.pr["base"]["repo"]["full_name"] = "other/repo"
    elif change == "closed":
        wire.pr["state"] = "closed"
    else:
        wire.pr["merged"] = True
    assert evaluate(client)[-1] is None
    assert wire.sent[-1] == ("pulls/7", 1)


def test_branch_refusal_allows_an_independent_pr_without_retry(ready_wire):
    client, wire = ready_wire
    wire.deny = ("branches/main", 1)
    assert evaluate(client)[-1] is None
    assert wire.sent == INVENTORY + [wire.deny]
    wire.deny = None
    wire.pr["number"] = 8
    assert evaluate(client, number=8)[-1] is not None
    assert wire.sent[-1] == ("pulls/8", 1)


def test_truncated_second_check_page_cannot_be_treated_as_a_complete_inventory(ready_wire):
    client, wire = ready_wire
    wire.checks.extend({**CHECK, "id": i + 1000, "name": f"extra-{i}"} for i in range(100))
    wire.partial = "checks"
    _, progress, _, verdict = evaluate(client)
    assert progress.ci_state is CIEvidenceState.UNAVAILABLE and verdict is None
    assert wire.sent == INVENTORY + [(f"commits/{HEAD}/check-runs", 2)]
