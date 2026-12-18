"""Native CI evidence reaches the real adversarial prompt without gate authority."""

from __future__ import annotations

import io
import json
import sys
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.adversarial_validator import AdversarialValidationContext, IssueRequirement, _ci_decision_evidence_equivalent, format_ci_execution_evidence, run_adversarial_validation
from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_observation import CheckExecutionIdentity, CheckObservation, CIConclusion, WorkflowExecutionIdentity
from auto_coder.ci_repair_authority import CIRepairAuthority, ci_fact_identity, evaluate_ci_repair_snapshot
from auto_coder.ci_repair_feedback import build_ci_repair_feedback
from auto_coder.ci_review_evidence import CIReviewEvidenceLimits, collect_ci_review_evidence
from auto_coder.github_ci_observer import ci_read_phase, end_ci_read_phase
from auto_coder.reviewer_session_registry import ReviewerSessionRegistry
from auto_coder.util.github_action import _check_github_actions_status, ci_watch_fingerprint
from auto_coder.utils import CommandResult

REPOSITORY = "owner/repo"
HEAD = "a" * 40
PR = {"number": 7, "head": {"sha": HEAD}, "base": {"sha": "b" * 40}}
RESPONSE = json.dumps(
    {
        "result": "INCONCLUSIVE",
        "summary": "Execution output inspected; semantic adjudication remains incomplete.",
        "decision_critical_evidence_gaps": [{"requirement_id": "#1/REQ-001", "evidence_needed": "Independent evidence of dependency acquisition behavior", "recovery_attempts": ["Inspected available CI execution evidence; semantics remain undecided."]}],
        "requirement_coverage": [{"requirement_id": "#1/REQ-001", "status": "UNVERIFIED", "evidence": "No semantic conclusion from aggregate CI success."}],
    }
)


class NativeCI:
    """Controlled native API, shared by the production observer and collector."""

    def __init__(self) -> None:
        self.actions = self
        self.checks = SimpleNamespace(list_for_ref=lambda *args, **kwargs: {"check_runs": []})
        self.run = {
            "id": 10,
            "workflow_id": 2,
            "run_attempt": 1,
            "head_sha": HEAD,
            "path": ".github/workflows/environment.yml",
            "status": "completed",
            "conclusion": "success",
            "repository": {"full_name": REPOSITORY},
            "event": "pull_request",
            "pull_requests": [{"number": 7, "head": {"sha": HEAD}}],
        }
        self.jobs = [{"id": 100, "run_id": 10, "run_attempt": 1, "head_sha": HEAD, "name": "Environment verification", "status": "completed", "conclusion": "success"}]
        self.log: str | bytes = "HTTP 403 reproduced\nRequired dependency refused exclusion\nBrowser launched\n"
        self.log_error = False
        self.downloads: list[int] = []
        self.run_reads = 0
        self.run_override: dict[str, object] = {}
        self.on_download = lambda: None
        self.on_run_read = lambda: None
        self.catalog_total: int | None = None

    def api_for(self, repository: str, **kwargs: object) -> NativeCI:
        assert repository == REPOSITORY
        return self

    def authority_key_for(self, repository: str, **kwargs: object) -> str:
        return "controlled-native-credential"

    def list_workflow_runs_for_repo(self, *args: object, **kwargs: object) -> dict[str, object]:
        return {"workflow_runs": [dict(self.run)]}

    def __call__(self, path: str, *, verb: str, query: dict[str, int] | None = None) -> dict[str, object]:
        assert verb == "GET"
        if path.endswith("/jobs"):
            assert path == f"/repos/{REPOSITORY}/actions/runs/10/attempts/{self.run['run_attempt']}/jobs"
            assert query is not None
            return {"jobs": self.jobs[: query["per_page"]], "total_count": self.catalog_total if self.catalog_total is not None else len(self.jobs)}
        assert path == f"/repos/{REPOSITORY}/actions/runs/10"
        self.run_reads += 1
        self.on_run_read()
        return {**self.run, **self.run_override}

    def download_job_logs_for_workflow_run(self, *, owner: str, repo: str, job_id: int) -> str | bytes:
        assert f"{owner}/{repo}" == REPOSITORY
        self.downloads.append(job_id)
        self.on_download()
        if self.log_error:
            raise RuntimeError("native log not available")
        return self.log


def _context() -> AdversarialValidationContext:
    return AdversarialValidationContext(
        repo_name=REPOSITORY,
        pr_number=7,
        pr_title="Environment acquisition",
        pr_diff="diff content",
        changed_tests=["scripts/tests/environment.spec.ts"],
        issue_context="REQ-001: dependency acquisition must be safe",
        issue_requirements=[IssueRequirement("#1/REQ-001", "Dependency acquisition must be safe")],
    )


def _review(api: NativeCI, tmp_path: Path, *, response: str = RESPONSE, correction: bool = False, context: AdversarialValidationContext | None = None):
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("controlled", "codex", "test")
    manager._last_session_id = "controlled-session"
    manager.continue_session.return_value = RESPONSE
    context = context or _context()
    config = AutomationConfig()
    with ci_read_phase("production-ci-review-test"):
        status = _check_github_actions_status(REPOSITORY, PR, config, api)
        api.observed_status = status

        def refresh():
            end_ci_read_phase("target-correction-refresh")
            api.run["run_attempt"] = 2
            api.jobs[0]["run_attempt"] = 2
            api.log = "New attempt provides fresh execution output"
            return _check_github_actions_status(REPOSITORY, PR, config, api)

        with (
            patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
            patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=response) as prompt,
            patch("auto_coder.adversarial_validator.CommandExecutor.run_command", return_value=CommandResult(True, HEAD, "", 0)),
        ):
            result = run_adversarial_validation(
                REPOSITORY,
                PR,
                config,
                github_client=api,
                backend_manager=manager,
                session_registry=ReviewerSessionRegistry(tmp_path / "sessions.json"),
                ci_status=status,
                refresh_ci_status=refresh if correction else None,
                execution_cwd=str(tmp_path) if correction else None,
            )
    return result, prompt.call_args.args[0], manager


def _payload(prompt: str, *, correction: bool = False) -> dict:
    heading = "Current exact-head CI evidence: " if correction else "Exact-head CI execution evidence carried from production PR processing:\n"
    return json.JSONDecoder().raw_decode(prompt.split(heading, 1)[1].lstrip())[0]


def test_successful_native_logs_reach_production_review_without_success_claims(tmp_path: Path) -> None:
    api = NativeCI()
    result, prompt, _ = _review(api, tmp_path)
    payload = _payload(prompt)
    evidence = payload["job_execution_evidence"]
    assert evidence["disposition"] == "complete"
    assert (evidence["repository"], evidence["pr_number"], evidence["admitted_head_sha"]) == (REPOSITORY, 7, HEAD)
    assert evidence["observation_cycle"] == payload["observation"]["cycle_id"]
    run = evidence["runs"][0]
    assert (run["workflow_path"], run["run_id"], run["run_attempt"], run["associated_head_sha"]) == (api.run["path"], "10", 1, HEAD)
    assert run["checkout_provenance"].startswith("UNKNOWN")
    assert run["jobs"][0]["log"] == api.log
    assert run["jobs"][0]["conclusion"] == "success"
    assert payload["provider_facts"][0]["successful_test_targets"] == []
    assert result.result == "INCONCLUSIVE"
    assert result.findings == []
    assert not result.is_pass


@pytest.mark.parametrize("field,value", [("run_id", 999), ("run_attempt", 3), ("head_sha", "c" * 40)])
def test_wrong_native_job_identity_never_reaches_prompt(tmp_path: Path, field: str, value: object) -> None:
    api = NativeCI()
    api.jobs[0][field] = value
    result, prompt, _ = _review(api, tmp_path)
    job = _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]
    assert job["disposition"] == "mismatched"
    assert job["log"] == ""
    assert api.downloads == []
    assert result.findings == []


def test_invalidation_during_collection_discards_logs_and_current_aggregate(tmp_path: Path) -> None:
    api = NativeCI()
    api.on_download = lambda: end_ci_read_phase("webhook invalidated observation")
    result, prompt, _ = _review(api, tmp_path)
    payload = _payload(prompt)
    assert payload["job_execution_evidence"]["disposition"] == "superseded"
    assert payload["job_execution_evidence"]["runs"] == []
    assert payload["observation"]["availability"] == "superseded"
    assert payload["provider_facts"] == []
    assert payload["gate_pass_eligible"] is False
    assert "HTTP 403 reproduced" not in prompt
    assert result.findings == []


def test_new_native_attempt_during_download_discards_previous_attempt_output(tmp_path: Path) -> None:
    api = NativeCI()
    api.on_download = lambda: api.run_override.update(run_attempt=2)
    _, prompt, _ = _review(api, tmp_path)
    payload = _payload(prompt)
    evidence = payload["job_execution_evidence"]
    assert evidence["disposition"] == "superseded"
    assert evidence["runs"] == []
    assert "identity mismatch" in evidence["diagnostic"]
    assert payload["provider_facts"] == []
    assert payload["gate_pass_eligible"] is False
    assert payload["observation"]["availability"] == "superseded"
    assert "HTTP 403 reproduced" not in prompt


def test_unavailable_log_is_diagnostic_without_fabricated_finding(tmp_path: Path) -> None:
    api = NativeCI()
    api.log_error = True
    result, prompt, _ = _review(api, tmp_path)
    job = _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]
    assert job["disposition"] == "unavailable"
    assert job["log"] == ""
    assert result.result == "INCONCLUSIVE"
    assert result.findings == []


def test_log_excerpts_are_redacted_and_explicitly_truncated(tmp_path: Path) -> None:
    api = NativeCI()
    api.log = "ghp_secretforredaction\n" + "actual output " * 1000
    _, prompt, _ = _review(api, tmp_path)
    job = _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]
    assert job["disposition"] == "truncated"
    assert len(job["log"]) == 4000
    assert job["log"].startswith("[REDACTED]")
    assert "ghp_secretforredaction" not in prompt


@pytest.mark.parametrize(
    "report,conclusion",
    [
        ("tests/test_environment.py::test_dependency_acquisition PASSED", "success"),
        ("tests/test_environment.py::test_dependency_acquisition FAILED", "failure"),
        ("tests/test_environment.py::test_unrelated PASSED", "success"),
        ("tests/test_environment.py::test_dependency_acquisition SKIPPED", "success"),
        ("................................. 33 passed", "success"),
    ],
)
def test_ordinary_review_scopes_execution_and_remaining_uncertainty(tmp_path, report, conclusion):
    api = NativeCI()
    api.run["conclusion"] = api.jobs[0]["conclusion"] = conclusion
    api.log = report
    with patch("auto_coder.adversarial_validator.run_exact_head_dynamic_check") as replay:
        result, prompt, _ = _review(api, tmp_path)
    payload = _payload(prompt)
    run = payload["job_execution_evidence"]["runs"][0]
    assert run["checkout_provenance"].startswith("UNKNOWN")
    assert (run["run_id"], run["run_attempt"]) == ("10", 1)
    (job,) = run["jobs"]
    assert (job["job_id"], job["status"], job["conclusion"], job["log"]) == (100, "completed", conclusion, report)
    assert payload["provider_facts"][0]["successful_test_targets"] == []
    assert api.downloads == [100]
    policy = " ".join(prompt.split())
    assert "Reuse proven success for the exact suite or named case" in policy
    assert "trusted evidence establishes the same tested content. Keep its merge attribution" in policy
    assert "Missing local tools or a merge checkout alone do not justify replay" in policy
    assert "Dots and totals preserve the reported suite outcome but cannot identify a case" in policy
    assert "report execution as unconfirmed, not unexecuted" in policy
    assert "exhaust useful inspection within the existing recovery budget" in policy
    assert "exact Requirement ID and subbehavior" in policy
    assert "assertions and current CI inspected, why they leave a decision-critical gap and the smallest verification" in policy
    assert "Uncertainty alone proves neither a defect nor a material test-oracle gap" in policy
    replay.assert_not_called()
    assert result.result == "INCONCLUSIVE"
    assert not result.is_pass
    assert result.findings == []


def test_target_correction_recollects_new_observation_and_attempt(tmp_path: Path) -> None:
    api = NativeCI()
    requested = json.loads(RESPONSE)
    requested["dynamic_check_requested"] = "run environment tests"
    _, prompt, manager = _review(api, tmp_path, response=json.dumps(requested), correction=True)
    correction_prompt = manager.continue_session.call_args.args[1]
    initial = _payload(prompt)["job_execution_evidence"]
    corrected = _payload(correction_prompt, correction=True)["job_execution_evidence"]
    policy = " ".join(correction_prompt.split())
    assert "including a proven same-content merge checkout" in policy
    assert "Anonymous totals cannot identify a case" in policy
    assert "Avoid replay unless a concrete question remains" in policy
    assert "why current assertions and CI fall short, and the smallest useful check" in policy
    assert initial["runs"][0]["run_attempt"] == 1
    assert corrected["runs"][0]["run_attempt"] == 2
    assert corrected["observation_cycle"] != initial["observation_cycle"]
    assert corrected["runs"][0]["jobs"][0]["log"] == "New attempt provides fresh execution output"
    assert "HTTP 403 reproduced" not in correction_prompt


def test_catalog_limits_retain_metadata_and_identify_omitted_logs() -> None:
    api = NativeCI()
    api.jobs.extend({**api.jobs[0], "id": 100 + index} for index in range(1, 30))
    limits = CIReviewEvidenceLimits(max_jobs_per_run=3, max_logs=1, max_log_characters=12)
    with ci_read_phase("catalog-budgets"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=limits)
    assert evidence.runs[0].omitted_job_count == 27
    assert len(evidence.runs[0].jobs) == 3
    assert [job.disposition for job in evidence.runs[0].jobs] == ["truncated", "omitted", "omitted"]
    assert api.downloads == [100]


def test_incomplete_job_catalog_is_not_presented_as_empty_complete() -> None:
    api = NativeCI()
    api.catalog_total = 5
    with ci_read_phase("incomplete-catalog"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD)
    assert evidence.disposition == "partial"
    assert evidence.runs[0].omitted_job_count is None
    assert "incomplete native job catalog" in evidence.runs[0].diagnostic
    assert api.downloads == []


def test_job_archive_is_read_with_decompression_budget() -> None:
    api = NativeCI()
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("step.txt", "verification output\n" * 1000)
    api.log = data.getvalue()
    with ci_read_phase("archive-budget"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_log_bytes=500))
    job = evidence.runs[0].jobs[0]
    assert job.disposition == "truncated"
    assert len(job.log.encode("utf-8")) == 500


def test_mismatched_admitted_subject_does_not_read_provider() -> None:
    api = NativeCI()
    with ci_read_phase("subject-mismatch"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        observation = replace(status.observation, subject=replace(status.observation.subject, pr_number=8))
        evidence = collect_ci_review_evidence(api, observation, REPOSITORY, 7, HEAD)
    assert evidence.disposition == "mismatched"
    assert api.run_reads == 0
    assert api.downloads == []


class MultiWorkflowCI(NativeCI):
    """Representative CI shape: earlier workflows, then a 69-job workflow."""

    def __init__(self) -> None:
        super().__init__()
        self.run["path"] = ".github/workflows/ci.yml"
        self.jobs = [{**self.jobs[0], "id": 100 + index, "name": f"Guard check {index}"} for index in range(69)]
        self.jobs[21]["name"] = "e2e-test / Verify bounded direct-runner OS acquisition"
        self.other_runs = [{**self.run, "id": 20 + index, "workflow_id": 30 + index, "path": f".github/workflows/0{index}-guard.yml"} for index in range(3)]

    def list_workflow_runs_for_repo(self, *args: object, **kwargs: object) -> dict[str, object]:
        return {"workflow_runs": [*self.other_runs, dict(self.run)]}

    def __call__(self, path: str, *, verb: str, query: dict[str, int] | None = None) -> dict[str, object]:
        for run in self.other_runs:
            run_path = f"/repos/{REPOSITORY}/actions/runs/{run['id']}"
            if path == run_path:
                return run
            if path == f"{run_path}/attempts/1/jobs":
                return {"total_count": 1, "jobs": [{**self.jobs[0], "id": 1000 + run["id"], "run_id": run["id"], "name": "Unrelated guard"}]}
        return super().__call__(path, verb=verb, query=query)


def test_context_hints_reach_late_native_job_after_cataloging_all_runs(tmp_path: Path) -> None:
    api = MultiWorkflowCI()
    context = _context()
    context.all_changed_files = ["scripts/direct-runner-os-acquisition.sh"]
    context.issue_requirements[0] = IssueRequirement("#1/REQ-001", "Direct-runner OS acquisition must stop when required dependencies cannot be acquired")
    _, prompt, _ = _review(api, tmp_path, context=context)
    evidence = _payload(prompt)["job_execution_evidence"]
    assert len(evidence["runs"]) == 4
    workflow = next(run for run in evidence["runs"] if run["run_id"] == "10")
    assert workflow["omitted_job_count"] == 44
    assert len(workflow["jobs"]) == 25
    assert api.downloads[0] == 121
    assert len(api.downloads) == 8
    assert workflow["jobs"][21]["log"] == api.log
    assert all(fact["successful_test_targets"] == [] for fact in _payload(prompt)["provider_facts"] if "successful_test_targets" in fact)


class OverBudgetCI(MultiWorkflowCI):
    """Five native workflow shapes, with more execution jobs than log slots."""

    def __init__(self, workflow_path: str) -> None:
        super().__init__()
        self.run.update(id=49327432897, workflow_id=219345642, path=workflow_path)
        self.run["check_suite_id"] = 133345290891
        self.other_runs = [{**self.run, "id": 20 + index, "workflow_id": 30 + index, "check_suite_id": 2000 + index, "path": f".github/workflows/{name}.yml"} for index, name in enumerate(("a-node26", "b-compose", "c-hosting", "d-hosting-compose-preview"))]
        self.jobs[21]["name"] = "Server unit shard"
        self.jobs[22]["name"] = "Browser execution"
        for job in self.jobs:
            job["run_id"] = 49327432897
        self.jobs[21]["id"] = 151788440709
        self.jobs[22]["id"] = 151788608591
        self.requests: list[str] = []
        self.raw_checks = [
            {
                "id": job["id"],
                "name": job["name"],
                "head_sha": HEAD,
                "status": "completed",
                "conclusion": "success",
                "app": {"id": 15368, "slug": "github-actions"},
                "check_suite": {"id": self.run["check_suite_id"]},
                "details_url": f"https://github.com/{REPOSITORY}/actions/runs/49327432897/job/{job['id']}",
            }
            for job in self.jobs[21:23]
        ]
        self.checks.list_for_ref = self.list_for_ref

    def list_for_ref(self, *args: object, **kwargs: object) -> dict[str, object]:
        self.requests.append("checks")
        assert args == ("owner", "repo")
        assert kwargs == {"ref": HEAD, "per_page": 100, "page": 1}
        return {"total_count": len(self.raw_checks), "check_runs": self.raw_checks}

    def list_workflow_runs_for_repo(self, *args: object, **kwargs: object) -> dict[str, object]:
        self.requests.append("workflows")
        assert args == ("owner", "repo")
        assert kwargs == {"head_sha": HEAD, "per_page": 100, "page": 1}
        return super().list_workflow_runs_for_repo(*args, **kwargs)

    def __call__(self, path: str, *, verb: str, query: dict[str, int] | None = None) -> dict[str, object]:
        self.requests.append(path)
        if path.endswith("/jobs"):
            assert query == {"per_page": 25, "page": 1}
            if "/runs/49327432897/" not in path:
                run_id = int(path.split("/runs/", 1)[1].split("/", 1)[0])
                return {"total_count": 12, "jobs": [{**self.jobs[0], "id": run_id * 100 + index, "run_id": run_id, "name": "Auxiliary guard"} for index in range(12)]}
            assert path == f"/repos/{REPOSITORY}/actions/runs/49327432897/attempts/{self.run['run_attempt']}/jobs"
            return {"total_count": len(self.jobs), "jobs": self.jobs[:25]}
        assert verb == "GET" and query is None
        for run in [*self.other_runs, self.run]:
            if path == f"/repos/{REPOSITORY}/actions/runs/{run['id']}":
                return dict(run)
        raise AssertionError(f"Unexpected native request: {path}")


@pytest.mark.parametrize("workflow_path", [".github/workflows/ci.yml", ".github/workflows/z-renamed.yml"])
@pytest.mark.parametrize(
    "association",
    [
        "current",
        "wrong-attempt",
        "unassociated",
        "renamed-check",
        "foreign-app",
        "forged-app",
        "wrong-head",
        "wrong-suite",
        "missing-suite",
        "inconsistent-suite",
        "missing-run",
        "ambiguous-suite",
        "ambiguous-run",
        "duplicate-check",
        "rerun",
        "foreign-url",
        "inconsistent-url",
        "wrong-job",
        "missing",
        "invalidated",
    ],
)
def test_ordinary_review_prioritizes_attributable_execution_with_fixed_budgets(tmp_path: Path, workflow_path: str, association: str) -> None:
    api = OverBudgetCI(workflow_path)
    context = _context()
    context.changed_tests = ["server/unit/mcp-create-item.test.ts", "browser/execution.spec.ts"]
    context.all_changed_files = ["hosting/compose/node26/preview/server/unit/browser/execution.ts"]
    if association == "wrong-attempt":
        for check in api.raw_checks:
            check["run_attempt"] = 2
    elif association == "unassociated":
        for check in api.raw_checks:
            check.pop("details_url")
    elif association == "renamed-check":
        for check in api.raw_checks:
            check["name"] = "Auxiliary guard"
    elif association in {"foreign-app", "forged-app"}:
        for check in api.raw_checks:
            check["app"] = {"id": 15368 if association == "foreign-app" else 99999, "slug": "foreign-app" if association == "foreign-app" else "github-actions"}
    elif association == "wrong-head":
        for check in api.raw_checks:
            check["head_sha"] = "c" * 40
    elif association in {"wrong-suite", "missing-suite"}:
        for check in api.raw_checks:
            check["check_suite"] = {"id": 99999} if association == "wrong-suite" else {}
    elif association == "inconsistent-suite":
        api.run["check_suite_id"] = 99999
    elif association == "missing-run":
        for check in api.raw_checks:
            check["details_url"] = check["details_url"].replace("/runs/49327432897/", "/runs/999/")
    elif association == "ambiguous-suite":
        api.other_runs[0]["check_suite_id"] = api.run["check_suite_id"]
    elif association == "ambiguous-run":
        api.other_runs[0]["id"] = 49327432897
    elif association == "duplicate-check":
        api.raw_checks += [dict(check) for check in api.raw_checks]
    elif association == "rerun":
        api.run["run_attempt"] = 2
    elif association in {"foreign-url", "inconsistent-url", "wrong-job"}:
        for check in api.raw_checks:
            if association == "foreign-url":
                check["details_url"] = check["details_url"].replace(REPOSITORY, "foreign/repo")
            elif association == "inconsistent-url":
                check["html_url"] = check["details_url"].replace("/runs/49327432897/", "/runs/20/")
            else:
                check["details_url"] = check["details_url"].rsplit("/", 1)[0] + "/999"
    elif association == "missing":
        api.raw_checks = []

    if association == "invalidated":
        api.on_download = lambda: end_ci_read_phase("superseded-during-log-read")
    result, prompt, _ = _review(api, tmp_path, context=context)
    payload = _payload(prompt)
    evidence = payload["job_execution_evidence"]
    assert result.result == "INCONCLUSIVE"
    assert not result.is_pass
    assert payload["gate_pass_eligible"] is (association not in {"wrong-head", "invalidated"})
    assert all(fact.get("successful_test_targets", []) == [] for fact in payload["provider_facts"])
    if association == "current":
        assert evidence["runs"][0]["run_id"] == "49327432897"
    status = api.observed_status
    snapshot = status.observation
    assert snapshot is not None
    for check in (fact for fact in snapshot.facts if isinstance(fact, CheckObservation)):
        assert check.execution == CheckExecutionIdentity("99999" if association == "forged-app" else "15368", check.execution.check_id)
        assert check.repair_trigger is check.timeout_job_id is check.job_timeout_seconds is None
        assert dict(snapshot.retrieval_executions).get(check.execution) == (WorkflowExecutionIdentity("219345642", "49327432897", 1) if association in {"current", "renamed-check", "invalidated"} else None)
    if association not in {"wrong-head", "invalidated"}:
        stripped = replace(status, observation=replace(snapshot, retrieval_executions=()))
        assert _ci_decision_evidence_equivalent(status, stripped)
        assert format_ci_execution_evidence(status) == format_ci_execution_evidence(stripped)
    assert api.requests.count("workflows") == api.requests.count("checks") == 1
    catalogs = [path for path in api.requests if path.endswith("/jobs")]
    if association == "wrong-head":
        assert evidence["disposition"] == "partial"
        assert evidence["runs"] == []
        assert catalogs == api.downloads == []
        assert len(api.requests) == 2
        return
    assert len(catalogs) == 4
    assert len(api.downloads) <= 8
    assert len(api.requests) + len(api.downloads) <= 22
    if association == "invalidated":
        assert evidence["disposition"] == "superseded"
        assert evidence["runs"] == []
        return
    assert len(api.requests) + len(api.downloads) == 22
    assert evidence["omitted_run_count"] == 1
    assert evidence["disposition"] == "partial"
    assert len(api.downloads) == 8
    run_paths = [f"/repos/{REPOSITORY}/actions/runs/{run['run_id']}" for run in evidence["runs"]]
    catalog_reads = [entry for run, path in zip(evidence["runs"], run_paths) for entry in (path, f"{path}/attempts/{run['run_attempt']}/jobs")]
    assert api.requests == ["workflows", "checks", *catalog_reads, *run_paths]
    assert sum(len(job["log"]) for run in evidence["runs"] for job in run["jobs"]) <= 24000
    if association == "current":
        assert [run["run_id"] for run in evidence["runs"]] == ["49327432897", "23", "20", "21"]
        assert api.downloads[:2] == [151788440709, 151788608591]
        primary = evidence["runs"][0]
        assert primary["omitted_job_count"] == 44
        assert primary["jobs"][21]["log"] == api.log
        assert primary["jobs"][22]["log"] == api.log
        assert primary["jobs"][0]["disposition"] == "omitted"
        assert [(fact["workflow_id"], fact["run_id"], fact["run_attempt"]) for fact in payload["provider_facts"] if fact["kind"] == "check"] == [(None, None, None)] * 2
    else:
        assert [run["run_id"] for run in evidence["runs"]] == ["23", "49327432897" if association == "ambiguous-run" else "20", "21", "22"]
        assert evidence["omitted_run_ids"] == ["49327432897"]


@pytest.mark.parametrize("conclusion", ["success", "failure", "skipped", "pending"])
def test_raw_native_retrieval_ties_leave_gate_and_repair_facts_identical(conclusion: str) -> None:
    api = OverBudgetCI(".github/workflows/generic.yml")
    # Supplied #6164 native identities. The check payload has no run_attempt.
    for check in api.raw_checks:
        check.update(conclusion=None if conclusion == "pending" else conclusion, status="in_progress" if conclusion == "pending" else "completed")
    statuses = []
    for trusted in (True, False):
        if not trusted:
            for check in api.raw_checks:
                check["app"]["slug"] = "untrusted-app"
        with ci_read_phase(f"native-retrieval-gate-neutral-{trusted}"):
            statuses.append(_check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api))
    before, after = statuses
    if conclusion in {"success", "skipped"}:
        pr = {**PR, "id": 7, "state": "open", "merged": False, "draft": False, "base": {**PR["base"], "repo": {"full_name": REPOSITORY}, "ref": "main"}}
        fingerprint = ci_watch_fingerprint(REPOSITORY, pr, before)
        assert fingerprint is not None
        assert fingerprint == ci_watch_fingerprint(REPOSITORY, pr, after)
    assert (before.success, before.in_progress, before.error, before.ids, before.waiting_runs) == (conclusion in {"success", "skipped"}, conclusion == "pending", None, [20, 21, 22, 23, 49327432897], [])
    assert (after.success, after.in_progress, after.error, after.ids, after.waiting_runs) == (before.success, before.in_progress, before.error, before.ids, before.waiting_runs)
    assert _ci_decision_evidence_equivalent(before, after)
    assert before.observation.facts == after.observation.facts
    assert [repr(fact) for fact in before.observation.facts] == [repr(fact) for fact in after.observation.facts]
    assert [ci_fact_identity(fact) for fact in before.observation.facts] == [ci_fact_identity(fact) for fact in after.observation.facts]
    assert evaluate_ci_repair_snapshot(before.observation) == evaluate_ci_repair_snapshot(after.observation)
    if conclusion == "failure":
        assert build_ci_repair_feedback(CIRepairAuthority(True, "current exact-head CI failure", HEAD, before.observation)) == build_ci_repair_feedback(CIRepairAuthority(True, "current exact-head CI failure", HEAD, after.observation))
    assert dict(before.observation.retrieval_executions) == {CheckExecutionIdentity("15368", job): WorkflowExecutionIdentity("219345642", "49327432897", 1) for job in ("151788440709", "151788608591")}
    assert after.observation.retrieval_executions == ()
    assert api.requests == ["workflows", "checks", "workflows", "checks"]
    assert api.downloads == []


@pytest.mark.parametrize("as_bytes", [False, True])
def test_large_native_text_retains_actual_source_tail_before_both_budgets(tmp_path: Path, as_bytes: bool) -> None:
    api = NativeCI()
    log = "SOURCE START ghp_secretforredaction\n" + "runner setup output\n" * 20000 + "\nFINAL REQUIRED ACQUISITION RESULT"
    api.log = log.encode("utf-8") if as_bytes else log
    _, prompt, _ = _review(api, tmp_path)
    job = _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]
    assert job["disposition"] == "truncated"
    assert job["log_excerpt_scope"] == "source_head_and_tail"
    assert job["log"].startswith("SOURCE START [REDACTED]")
    assert job["log"].endswith("FINAL REQUIRED ACQUISITION RESULT")
    assert "OUTPUT OMITTED BY EVIDENCE BUDGET" in job["log"]
    assert len(job["log"]) == 4000
    assert "ghp_secretforredaction" not in prompt


def test_unavailable_ci_log_does_not_override_independently_demonstrated_defect(tmp_path: Path) -> None:
    api = NativeCI()
    api.log_error = True
    response = json.dumps(
        {
            "result": "NEEDS_FIX",
            "summary": "The required dependency can be silently excluded.",
            "findings": [
                {
                    "finding_identity": "required-dependency-excluded",
                    "correction_identity": "required-dependency-exclusion",
                    "violated_requirement": "Dependency acquisition must be safe",
                    "reachability": "The ordinary acquisition path accepts the configured required package.",
                    "required_behavior": "Stop if a required dependency cannot be acquired.",
                    "actual_behavior": "The exclusion branch silently omits the required package and returns success.",
                    "counterexample": "A required package returns HTTP 403; the branch removes it from the install list and returns 0.",
                    "anchor_path": "scripts/acquire.sh",
                    "anchor_line": 20,
                    "evidence": "The unconditional exclusion branch at scripts/acquire.sh:20-24 returns exit 0 after deleting the required package from the install list.",
                    "evidence_classification": "DEMONSTRATED",
                    "requirement_id": "#1/REQ-001",
                }
            ],
            "requirement_coverage": [{"requirement_id": "#1/REQ-001", "status": "VIOLATED", "evidence": "The required package is removed by the current unconditional branch."}],
        }
    )
    result, prompt, _ = _review(api, tmp_path, response=response)
    assert _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]["disposition"] == "unavailable"
    assert result.result == "NEEDS_FIX"
    assert len(result.findings) == 1
    assert "silently omits" in result.findings[0].actual_behavior


def test_byte_boundaries_drop_secret_fragments_before_redaction() -> None:
    api = NativeCI()
    api.log = "safe start\nsk-" + "A" * 48 + "\n" + "middle\n" * 100 + "sk-" + "B" * 48 + "\nsafe end"
    with ci_read_phase("secret-boundary"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_log_bytes=100))
    job = evidence.runs[0].jobs[0]
    assert job.disposition == "truncated"
    assert job.log.startswith("safe start\n")
    assert job.log.endswith("safe end")
    assert "AAAA" not in job.log
    assert "BBBB" not in job.log
    assert "sk-" not in job.log


def test_archive_prefix_drops_partial_secret_boundary_line() -> None:
    api = NativeCI()
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("step.txt", "safe\n" + "x" * 475 + "\nsk-" + "A" * 48 + "\n" + "more output\n" * 1000)
    api.log = data.getvalue()
    with ci_read_phase("archive-secret-boundary"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_log_bytes=500))
    job = evidence.runs[0].jobs[0]
    assert job.disposition == "truncated"
    assert job.log_excerpt_scope == "archive_prefix; source tail unavailable"
    assert "AAAA" not in job.log
    assert "sk-" not in job.log


def test_conflicting_native_run_before_log_admission_suppresses_aggregate(tmp_path: Path) -> None:
    api = NativeCI()
    api.run_override["run_attempt"] = 2
    _, prompt, _ = _review(api, tmp_path)
    payload = _payload(prompt)
    assert payload["job_execution_evidence"]["disposition"] == "superseded"
    assert payload["provider_facts"] == []
    assert payload["gate_pass_eligible"] is False
    assert api.downloads == []


def test_hint_context_preserves_late_spec_and_adjacent_summary_before_cleanup(tmp_path: Path) -> None:
    api = NativeCI()
    test_path = "env-direct-runner-os-acquisition-5921b0ad.spec.ts"
    api.log = (
        "SOURCE BEGIN\n"
        + "runner bootstrap\n" * 25000
        + f"{test_path} (11 tests | 5 skipped)\n"
        + "required packages are acquired and an independent browser actually executes\n"
        + "nonroot Playwright acquisition closes its tee pipeline within the budget\n"
        + "Test Files 1 passed (1)\nTests 6 passed | 5 skipped (11)\n"
        + "actions/checkout credential cleanup\n" * 500
        + "SOURCE END\n"
    )
    context = _context()
    context.changed_tests = [test_path]
    context.all_changed_files = [test_path]
    _, prompt, _ = _review(api, tmp_path, context=context)
    payload = _payload(prompt)
    job = payload["job_execution_evidence"]["runs"][0]["jobs"][0]
    assert job["disposition"] == "truncated"
    assert job["log_excerpt_scope"] == "source_head_tail_and_hint_context"
    assert job["log"].startswith("SOURCE BEGIN")
    assert job["log"].endswith("SOURCE END\n")
    assert test_path in job["log"]
    assert "nonroot Playwright acquisition closes its tee pipeline" in job["log"]
    assert "Tests 6 passed | 5 skipped" in job["log"]
    assert job["log"].count("OUTPUT OMITTED BY EVIDENCE BUDGET") >= 2
    assert len(job["log"]) <= 4000
    assert payload["provider_facts"][0]["successful_test_targets"] == []


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("case", ["positive", "linux-size", "too-large", "wrong-selector", "unknown-source", "stale-context", "precheckout", "fork", "missing", "duplicate", "skipped", "drift", "wrong-step", "failed", "wrong-attempt", "replay", "omitted-test"])
def test_hosted_scenario_review(monkeypatch, tmp_path, direct, case):
    monkeypatch.setattr(sys.modules[__name__], "REPOSITORY", "outliner-online/outliner")
    api = NativeCI()
    api.run.update(head_repository={"full_name": REPOSITORY}, path=".github/workflows/ci.yml" if direct else ".github/workflows/native-ime-regression.yml")
    job = api.jobs[0]
    job.update(name="CI infrastructure / Verify bounded direct-runner OS acquisition" if direct else "ubuntu-firefox-fcitx5", check_run_url=f"https://api.github.com/repos/{REPOSITORY}/check-runs/22")
    if case == "wrong-attempt":
        job["run_attempt"] = 2
    job["steps"] = [{"name": "Set up job"}]
    api.log = ""

    def step(name, lines):
        number = len(job["steps"]) + 1
        stamp = f"2026-12-11T02:33:1{number}Z"
        job["steps"].append(dict(name=name, number=number, status="completed", conclusion="success", started_at=stamp, completed_at=stamp))
        api.log += "".join(f"{stamp} {line}\n" for line in lines)

    step("Checkout code", ["##[group]Run actions/checkout@v7", f"Syncing repository: {REPOSITORY}", "[command]/usr/bin/git log -1 --format=%H", HEAD])
    if direct:
        cases = """success observed-lookalike-rejected observed-total-failure-no-legacy observed-partial-fallback microsoft-only-no-ubuntu unavailable missing missing-unusable-browser nonroot-playwright-slow
        observed-layout-failover observed-unsafe-rejected microsoft-unrelated-403 install-failure slow prepared-inputs-missing prepared-inputs-mismatched nonroot-success
        observed-azure-layout-failover observed-azure-total-failure observed-azure-unsafe-rejected observed-azure-security-unavailable observed-base-only-fallback
        observed-west-primary-ready observed-west-failover observed-west-failed-candidate observed-west-missing-candidate observed-west-unsuitable-candidate""".split()
        if case == "omitted-test":
            cases.remove("nonroot-success")
        step(
            "Exercise real isolated package acquisition",
            [f"AC_TEST_START nonroot-success {HEAD} 10 1", *[f"{c}: elapsed=1200ms exit=0" for c in cases], f"AC_TEST_PASS nonroot-success {HEAD} 10 1 source=authenticated uid=1001 cache_owner=1001 firefox_revision=1500 locked_revision=1500 launched=true"],
        )
    else:
        if case != "omitted-test":
            step("Verify native selection observer and live controls", [f"AC_TEST_START fcitx5-mozc-reference {HEAD} 10 1", f"AC_TEST_PASS fcitx5-mozc-reference {HEAD} 10 1 composition=active selected=2 changed=1 controls=passed"])
        step("Native Firefox/Fcitx5 placement regression", [f"AC_TEST_START firefox-native {HEAD} 10 1", f"AC_TEST_PASS firefox-native {HEAD} 10 1 browser=firefox engine=fcitx5-mozc scenarios=4 controls=passed"])
    if case == "precheckout":
        job["steps"].insert(1, {"name": "Guard shell", "number": 2})
    if case == "fork":
        api.run["head_repository"] = {"full_name": "fork/repo"}
    if case == "replay":
        api.log = api.log.replace(" 10 1", " 10 2")
    if case == "missing":
        api.log = api.log.split("AC_TEST_START")[0]
    if case == "duplicate":
        api.log += api.log.splitlines()[-1] + "\n"
    if case == "drift":
        api.log = api.log.replace(HEAD + " ", "b" * 40 + " ")
    if case == "failed":
        api.log = api.log.replace("cache_owner=1001", "cache_owner=0").replace("controls=passed", "controls=failed")
    if case == "skipped":
        job["steps"][-1]["conclusion"] = "skipped"
    if case == "wrong-step":
        job["steps"][-1]["name"] = "Cleanup"
    context = _context()
    if case in {"linux-size", "too-large", "wrong-selector", "unknown-source", "stale-context"}:
        selector = api.run["path"] + "::" + job["name"]
        context = replace(context, adopted_specification_id="adopted", product_head_sha="b" * 40 if case == "stale-context" else HEAD, hosted_selector=selector + "x" if case == "wrong-selector" else selector)
        if case == "unknown-source":
            api.run.pop("head_repository")
        size = 524289 if case == "too-large" else 449567
        offset = api.log.rindex("\n", 0, api.log.index("AC_TEST_START")) + 1
        output = "2026-12-11T02:33:13Z Installing runner dependencies\n"
        count, remainder = divmod(size - len(api.log), len(output))
        padding = output * (count - 1) + output.rstrip() + "." * remainder + "\n"
        api.log = (api.log[:offset] + padding + api.log[offset:]).encode()
        assert len(api.log) == size
        if case == "linux-size":
            bounded = NativeCI()
            bounded.run, bounded.jobs, bounded.log = api.run.copy(), api.jobs, api.log
            with ci_read_phase("named-budget"):
                status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), bounded)
                jobs = []
                evidence = collect_ci_review_evidence(bounded, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_logs=1), hosted_selector=selector, hosted_jobs=jobs)
            assert not jobs and not evidence.runs[0].jobs[0].checkout_sha
            assert bounded.downloads == [100]
    result, prompt, _ = _review(api, tmp_path, context=context)
    assert len(result.hosted_jobs) == int(case in ("positive", "linux-size"))
    if case in ("positive", "linux-size"):
        assert api.downloads == [100] and api.run_reads == 2
        run = _payload(prompt)["job_execution_evidence"]["runs"][0]
        facts = run["jobs"][0]["scenario_results"]
        assert (run["run_id"], run["run_attempt"], run["jobs"][0]["job_id"]) == ("10", 1, 100)
        assert len(facts) == (28 if direct else 2)
        assert ("cache_owner=1001" if direct else "selected=2") in facts[0]
        assert "nonroot-success: elapsed=1200ms exit=0" in facts if direct else "firefox-native" in facts[1]


@pytest.mark.parametrize("case", ["standalone", "merge", "echo", "duplicate", "late-fork", "wrong-pr", "manual", "oversize", "workflow-failed"])
def test_named_hosted_job_uses_existing_reads(tmp_path, case):
    from auto_coder.hosted_issue_gate import HostedJob

    api = NativeCI()
    api.run["head_repository"] = {"full_name": REPOSITORY}
    if case == "late-fork":
        api.on_download = lambda: api.run_override.update(head_repository={"full_name": "fork/repo"})
    if case == "wrong-pr":
        api.run["pull_requests"][0]["number"] = 8
    if case == "manual":
        api.run["event"] = "workflow_dispatch"
    if case == "workflow-failed":
        api.run["conclusion"] = "failure"
    stamp = "2026-12-11T02:33:14Z"
    api.jobs[0].update(check_run_url=f"https://api.github.com/repos/{REPOSITORY}/check-runs/22", steps=[{"name": "Set up job"}, dict(name="Checkout code", number=2, status="completed", conclusion="success", started_at=stamp, completed_at=stamp)])
    lines = ["##[group]Run echo fake" if case == "echo" else "##[group]Run actions/checkout@v7", f"Syncing repository: {REPOSITORY}"]
    lines.extend(["[command]/usr/bin/git log -1 --format=%H", "c" * 40 if case == "merge" else HEAD] * (2 if case == "duplicate" else 1))
    api.log = "".join(f"{stamp} {line}\n" for line in lines)
    if case == "oversize":
        api.log += "x" * 300000
    result, _, _ = _review(api, tmp_path)
    assert result.hosted_jobs == ((HostedJob(REPOSITORY, 7, HEAD, "2", api.run["path"], "10", 1, 100, "Environment verification", HEAD, 22),) if case == "standalone" else ())
    assert api.downloads == ([] if case == "wrong-pr" else [100])
    assert api.run_reads == (1 if case == "wrong-pr" else 2)
