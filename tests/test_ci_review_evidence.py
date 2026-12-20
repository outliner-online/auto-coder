"""Native CI evidence reaches the real adversarial prompt without gate authority."""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import zipfile
from contextlib import nullcontext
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
        self.downloads: list[tuple[int, int]] = []
        self.archive: bytes | None = None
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

    def __call__(self, path: str, *, verb: str, query: dict[str, int] | None = None, max_response_bytes=None, max_download_seconds=None) -> dict[str, object]:
        assert verb == "GET"
        if path.endswith("/jobs"):
            assert path == f"/repos/{REPOSITORY}/actions/runs/{self.run['id']}/attempts/{self.run['run_attempt']}/jobs"
            assert query is not None
            return {"jobs": self.jobs[(query["page"] - 1) * query["per_page"] : query["page"] * query["per_page"]], "total_count": self.catalog_total if self.catalog_total is not None else len(self.jobs)}
        if path.endswith("/logs"):
            assert max_response_bytes is not None and max_download_seconds is not None
            assert path == f"/repos/{REPOSITORY}/actions/runs/{self.run['id']}/attempts/{self.run['run_attempt']}/logs"
            return self.attempt_logs(self.run["id"])
        assert path == f"/repos/{REPOSITORY}/actions/runs/{self.run['id']}"
        self.run_reads += 1
        self.on_run_read()
        return {**self.run, **self.run_override}

    def download_job_logs_for_workflow_run(self, **kwargs):
        pytest.fail("per-job log fan-out is forbidden")

    def attempt_logs(self, run_id):
        self.downloads.append((run_id, self.run["run_attempt"]))
        self.on_download()
        if self.log_error:
            raise RuntimeError("native log not available")
        if self.archive is not None:
            return self.archive
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            for index, job in enumerate(self.jobs):
                archive.writestr(f"{index}_{job['name'].replace('/', '_')}.txt", self.log)
        return buf.getvalue()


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


def _review(api: NativeCI, tmp_path: Path, *, response: str = RESPONSE, correction: bool = False, context: AdversarialValidationContext | None = None, inspect=None, backend="codex", reviewer=None):
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("controlled", backend, "test")
    manager._last_session_id = "controlled-session"
    manager.continue_session.return_value = RESPONSE
    if inspect:
        manager.continue_session.side_effect = lambda session, prompt, **kwargs: inspect(prompt, True) or RESPONSE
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
            patch("auto_coder.adversarial_validator.CommandExecutor") as executor,
        ):
            executor.run_command.return_value = CommandResult(True, HEAD, "", 0)
            if reviewer is not None:
                from auto_coder.backend_manager import run_llm_prompt

                prompt.side_effect = run_llm_prompt
            elif inspect:
                prompt.side_effect = lambda text, *args, **kwargs: inspect(text, False) or response
            result = run_adversarial_validation(
                REPOSITORY,
                PR,
                config,
                github_client=api,
                backend_manager=reviewer or manager,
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
    assert api.downloads == [(10, 1)]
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
    api.jobs.extend({**api.jobs[0], "id": 100 + index, "name": f"Job {index}"} for index in range(1, 30))
    limits = CIReviewEvidenceLimits(max_jobs_per_run=3, max_preview_logs=1, max_log_characters=12)
    with ci_read_phase("catalog-budgets"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=limits)
    assert evidence.runs[0].omitted_job_count == 27
    assert len(evidence.runs[0].jobs) == 3
    assert [job.disposition for job in evidence.runs[0].jobs] == ["ambiguous"] * 3
    assert api.downloads == []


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
        archive.writestr("0_Environment verification.txt", "verification output\n" * 1000)
    api.archive = data.getvalue()
    with ci_read_phase("archive-budget"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_log_bytes=500))
    job = evidence.runs[0].jobs[0]
    assert job.disposition == "truncated"
    assert job.log_source == "over_budget"
    assert job.search is None
    assert len(job.log.encode()) <= 500
    assert "EOF/size/CRC verified" in job.log_excerpt_scope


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

    def __call__(self, path: str, *, verb: str, query: dict[str, int] | None = None, **kwargs) -> dict[str, object]:
        for run in self.other_runs:
            run_path = f"/repos/{REPOSITORY}/actions/runs/{run['id']}"
            if path == f"{run_path}/attempts/1/logs":
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as archive:
                    archive.writestr("0_Unrelated guard.txt", self.log)
                self.downloads.append((run["id"], 1))
                return buf.getvalue()
            if path == run_path:
                return run
            if path == f"{run_path}/attempts/1/jobs":
                return {"total_count": 1, "jobs": [{**self.jobs[0], "id": 1000 + run["id"], "run_id": run["id"], "name": "Unrelated guard"}]}
        return super().__call__(path, verb=verb, query=query, **kwargs)


def test_context_hints_reach_late_native_job_after_cataloging_all_runs(tmp_path: Path) -> None:
    api = MultiWorkflowCI()
    context = _context()
    context.all_changed_files = ["scripts/direct-runner-os-acquisition.sh"]
    context.issue_requirements[0] = IssueRequirement("#1/REQ-001", "Direct-runner OS acquisition must stop when required dependencies cannot be acquired")
    _, prompt, _ = _review(api, tmp_path, context=context)
    evidence = _payload(prompt)["job_execution_evidence"]
    assert len(evidence["runs"]) == 4
    workflow = next(run for run in evidence["runs"] if run["run_id"] == "10")
    assert workflow["omitted_job_count"] == 0
    assert len(workflow["jobs"]) == 69
    assert api.downloads[0] == (10, 1)
    assert len(api.downloads) == 4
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

    def __call__(self, path, *, verb, query=None, **kwargs):
        self.requests.append(path)
        assert verb == "GET"
        for run in [*self.other_runs, self.run]:
            prefix = f"/repos/{REPOSITORY}/actions/runs/{run['id']}"
            if path == prefix:
                return dict(run)
            attempt = prefix + f"/attempts/{run['run_attempt']}"
            if path == attempt + "/jobs":
                assert query == {"per_page": 100, "page": 1}
                jobs = [dict(job, run_attempt=run["run_attempt"]) for job in self.jobs] if run is self.run else [dict(self.jobs[0], id=run["id"] * 100 + index, run_id=run["id"], name=f"Auxiliary guard {index}") for index in range(12)]
                return {"total_count": len(jobs), "jobs": jobs}
            if path == attempt + "/logs":
                self.downloads.append((run["id"], run["run_attempt"]))
                self.on_download()
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as archive:
                    names = [job["name"] for job in self.jobs] if run is self.run else [f"Auxiliary guard {index}" for index in range(12)]
                    for index, name in enumerate(names):
                        archive.writestr(f"{index}_{name.replace('/', '_')}.txt", self.log)
                return buf.getvalue()
        pytest.fail("Unexpected native request")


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
    assert payload["gate_pass_eligible"] is (association not in {"wrong-head", "invalidated", "ambiguous-run"})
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
    if association == "ambiguous-run":
        assert evidence["disposition"] == "superseded"
        assert evidence["runs"] == [] and api.downloads == []
        return
    assert len(catalogs) == 5
    primary_attempt = 2 if association == "rerun" else 1
    assert api.downloads[0] == (49327432897, primary_attempt)
    if association == "invalidated":
        assert evidence["disposition"] == "superseded"
        assert evidence["runs"] == []
        assert len(api.requests) == 13 and len(api.downloads) == 1
        return
    assert len(api.requests) == 22
    assert sorted(api.downloads) == [(20, 1), (21, 1), (22, 1), (23, 1), (49327432897, primary_attempt)]
    assert evidence["omitted_run_count"] == 0 and evidence["omitted_run_ids"] == []
    assert evidence["disposition"] == "complete"
    expected = ["49327432897", "23", "20", "21", "22"] if association == "current" else ["23", "20", "21", "22", "49327432897"]
    assert [run["run_id"] for run in evidence["runs"]] == expected
    run_paths = [f"/repos/{REPOSITORY}/actions/runs/{rid}" for rid in expected]
    catalog_reads = [entry for path in run_paths for entry in (path, f"{path}/attempts/{primary_attempt if path.endswith('/49327432897') else 1}/jobs")]
    archive_reads = [f"/repos/{REPOSITORY}/actions/runs/{rid}/attempts/{attempt}/logs" for rid, attempt in api.downloads]
    assert api.requests == ["workflows", "checks", *catalog_reads, *archive_reads, *run_paths]
    jobs = [job for run in evidence["runs"] for job in run["jobs"]]
    assert len(jobs) == 117 and sum(bool(job["log"]) for job in jobs) == 8
    assert sum(len(job["log"]) for job in jobs) <= 4000
    primary = next(run for run in evidence["runs"] if run["run_id"] == "49327432897")
    assert primary["omitted_job_count"] == 0
    assert [(job["job_id"], job["log"]) for job in primary["jobs"][21:23]] == [(151788440709, api.log), (151788608591, api.log)]
    assert primary["jobs"][0]["log"] == "" and primary["jobs"][0]["search"]
    if association == "current":
        assert [(fact["workflow_id"], fact["run_id"], fact["run_attempt"]) for fact in payload["provider_facts"] if fact["kind"] == "check"] == [(None, None, None)] * 2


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
    assert job.log_source == "over_budget"
    assert job.search is None
    assert (job.checkout, job.checkout_sha) == ("unknown", "")
    assert "EOF/size/CRC verified" in job.log_excerpt_scope
    assert len(job.log.encode()) <= 100
    assert evidence.disposition == "partial"
    assert api.downloads == [(10, 1)]
    assert "AAAA" not in job.log
    assert "BBBB" not in job.log
    assert "sk-" not in job.log


def test_archive_prefix_drops_partial_secret_boundary_line() -> None:
    api = NativeCI()
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("0_Environment verification.txt", "safe\n" + "x" * 475 + "\nsk-" + "A" * 48 + "\n" + "more output\n" * 1000)
    api.archive = data.getvalue()
    with ci_read_phase("archive-secret-boundary"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_log_bytes=500))
    job = evidence.runs[0].jobs[0]
    assert job.disposition == "truncated"
    assert job.log_source == "over_budget"
    assert "AAAA" not in job.log
    assert "sk-" not in job.log


@pytest.mark.parametrize("case", ["stored", "deflated", "crc", "short-size", "long-size", "eof", "aggregate", "no-lines"])
def test_over_limit_preview_requires_integrity_and_retains_no_searchable_source(case):
    from auto_coder.ci_review_logs import ReviewLogs

    api = NativeCI()
    text = b"safe start\nsk-" + b"A" * 48 + b"\n" + b"middle\n" * 20000 + b"sk-" + b"B" * 48 + b"\nsafe end"
    if case == "no-lines":
        text = b"sk-" + b"A" * 200000
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED if case == "stored" else zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("0_Environment verification.txt", text)
    payload = bytearray(buf.getvalue())
    central = payload.index(b"PK\x01\x02")
    if case == "crc":
        payload[central + 16] ^= 1
    elif case in {"short-size", "long-size"}:
        struct.pack_into("<I", payload, central + 24, len(text) + (-1 if case == "short-size" else 1))
    elif case == "eof":
        compressed_size = struct.unpack_from("<I", payload, central + 20)[0]
        struct.pack_into("<I", payload, central + 20, compressed_size - 1)
    api.archive = bytes(payload)
    logs = ReviewLogs()
    try:
        with ci_read_phase("bounded-over-limit-preview"):
            status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
            evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, review_logs=logs, limits=CIReviewEvidenceLimits(max_log_bytes=100, max_collection_bytes=100 if case == "aggregate" else 256 * 1024 * 1024))
        job = evidence.runs[0].jobs[0]
        assert api.downloads == [(10, 1)]
        assert evidence.disposition == "partial"
        assert job.search is None and logs.directory is None
        assert (job.checkout, job.checkout_sha) == ("unknown", "")
        assert len(job.log.encode()) <= 100
        assert "sk-" not in job.log and "AAAA" not in job.log and "BBBB" not in job.log
        if case in {"stored", "deflated"}:
            assert job.disposition == "truncated" and job.log_source == "over_budget"
            assert job.log.startswith("safe start\n") and job.log.endswith("safe end")
            assert "EOF/size/CRC verified" in job.log_excerpt_scope
        elif case in {"no-lines", "aggregate"}:
            assert job.disposition == job.log_source == "over_budget"
            assert job.log == ""
            if case == "aggregate":
                assert job.diagnostic == "Archive expansion exceeds remaining collection byte limit"
        else:
            assert job.disposition == job.log_source == "unavailable"
            assert job.log == ""
    finally:
        logs.clear()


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
@pytest.mark.parametrize("case", ["positive", "linux-size", "large-named", "search-only", "wrong-selector", "unknown-source", "stale-context", "precheckout", "fork", "missing", "duplicate", "skipped", "drift", "wrong-step", "failed", "wrong-attempt", "replay", "omitted-test"])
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
    if case in {"linux-size", "large-named", "search-only", "wrong-selector", "unknown-source", "stale-context"}:
        selector = api.run["path"] + "::" + job["name"]
        context = replace(context, adopted_specification_id="adopted", product_head_sha="b" * 40 if case == "stale-context" else HEAD, hosted_selector=selector + "x" if case == "wrong-selector" else selector)
        if case == "unknown-source":
            api.run.pop("head_repository")
        size = {"large-named": 2_288_958, "search-only": 4 * 1024**2 + 1}.get(case, 449567)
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
                evidence = collect_ci_review_evidence(bounded, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_hosted_slices=0), hosted_selector=selector, hosted_jobs=jobs)
            assert len(jobs) == 1 and evidence.runs[0].jobs[0].checkout_sha == HEAD and evidence.runs[0].jobs[0].scenario_results
            assert bounded.downloads == [(10, 1)]
    seen = []

    def inspect_archive(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        item = packet["runs"][0]["jobs"][0]
        assert not correction and item["log_source"] == "complete"
        path = Path(item["search"]["path"])
        seen.append(path)
        assert path.read_bytes() == api.log
        assert item["search"]["sha256"] == hashlib.sha256(api.log).hexdigest()
        assert item["preview_truncated"] and item["checkout"] == "standalone_head"

    inspect = inspect_archive if case in {"linux-size", "large-named", "search-only", "wrong-selector", "stale-context"} else None
    result, prompt, _ = _review(api, tmp_path, context=context, inspect=inspect, backend="muse" if inspect else "codex")
    if inspect:
        assert len(seen) == 1 and not seen[0].exists()
    assert len(result.hosted_jobs) == int(case in ("positive", "linux-size", "large-named"))
    if case in ("positive", "linux-size", "large-named"):
        assert api.downloads == [(10, 1)] and api.run_reads == 2
        run = _payload(prompt)["job_execution_evidence"]["runs"][0]
        facts = run["jobs"][0]["scenario_results"]
        assert (run["run_id"], run["run_attempt"], run["jobs"][0]["job_id"]) == ("10", 1, 100)
        assert len(facts) == (28 if direct else 2)
        assert ("cache_owner=1001" if direct else "selected=2") in facts[0]
        assert "nonroot-success: elapsed=1200ms exit=0" in facts if direct else "firefox-native" in facts[1]


@pytest.mark.parametrize("case", ["standalone", "merge", "echo", "duplicate", "late-fork", "late-failure", "late-attempt", "wrong-pr", "manual", "oversize", "workflow-failed"])
def test_named_hosted_job_uses_existing_reads(tmp_path, case):
    from auto_coder.hosted_issue_gate import HostedJob

    api = NativeCI()
    api.run["head_repository"] = {"full_name": REPOSITORY}
    if case == "late-fork":
        api.on_download = lambda: api.run_override.update(head_repository={"full_name": "fork/repo"})
    if case == "late-failure":
        api.on_download = lambda: api.run_override.update(conclusion="failure")
    if case == "late-attempt":
        api.on_download = lambda: api.run_override.update(run_attempt=2)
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
    assert api.downloads == ([] if case == "wrong-pr" else [(10, 1)])
    assert api.run_reads == (1 if case == "wrong-pr" else 2)


@pytest.mark.parametrize("editable", [False, True])
def test_ordinary_search_under_supervised_filesystem_policy(tmp_path, monkeypatch, editable):
    from auto_coder.invocation_process_supervisor import InvocationProcessSupervisor
    from auto_coder.utils import CommandExecutor, bind_supervised_command_execution
    from tests.test_filesystem_confinement import _boundary, _launch

    api = NativeCI()
    monkeypatch.setenv("TEST_API_TOKEN", "secret-in-environment")
    body = "routine runner output\n" * 52000
    api.log = "BEGIN\n" + body + "MIDDLE ghp_private secret-in-environment\n" + body + "END\n"
    expected = api.log.replace("ghp_private secret-in-environment", "[REDACTED] [REDACTED]").encode()
    seen = []

    def inspect(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        job = packet["runs"][0]["jobs"][0]
        assert (packet["phase"], job["log_source"], job["disposition"]) == ("initial", "complete", "truncated")
        assert "MIDDLE" not in prompt
        path = Path(job["search"]["path"])
        seen.append(path)
        assert job["search"] == {"path": str(path), "redacted_bytes": len(expected), "sha256": hashlib.sha256(expected).hexdigest()}
        request = replace(_launch(tmp_path, "", mode="editable" if editable else "no-edit"), backend_type="codex")
        (tmp_path / "caller/.git").mkdir()
        boundary = _boundary(request, tmp_path)
        supervisor = InvocationProcessSupervisor()
        code = """import sys
from pathlib import Path
path = Path(sys.argv[1])
for line in path.open():
    if line.startswith(('BEGIN', 'MIDDLE', 'END')):
        print(line.strip())
try:
    path.write_text('wrong')
except PermissionError:
    print('denied')
"""
        env = {"HOME": str(tmp_path), "AUTO_CODER_RUNTIME_ROOT": str(tmp_path)}
        with bind_supervised_command_execution(supervisor, boundary), patch.object(supervisor, "run", wraps=supervisor.run) as launch:
            result = CommandExecutor.run_command([sys.executable, "-c", code, str(path)], cwd=str(request.result_root), env=env)
        assert launch.call_args.args[0].runtime_inputs == (path.parent,)
        output = subprocess.check_output(["grep", "-E", "^(BEGIN|MIDDLE|END)", str(path)], text=True)
        assert output == "BEGIN\nMIDDLE [REDACTED] [REDACTED]\nEND\n"
        assert path.stat().st_mode & 0o777 == 0o400
        if os.environ.get("GITHUB_ACTIONS") != "true" and result.stderr == "the Linux runtime does not provide usable Landlock confinement":
            assert not result.success and result.process_observation.started is False
            assert result.stdout == ""
        else:
            assert result.success, result.stderr
            assert result.stdout == "BEGIN\nMIDDLE [REDACTED] [REDACTED]\nEND\ndenied\n"
        assert path.read_bytes() == expected

    result, _, _ = _review(api, tmp_path, inspect=inspect)
    assert result.result == "INCONCLUSIVE"
    assert len(seen) == 1 and not seen[0].parent.exists()
    assert (api.downloads, api.run_reads) == ([(10, 1)], 2)


def test_correction_replaces_prior_phase_files(tmp_path):
    api = NativeCI()
    seen = []

    def inspect(prompt, correction):
        packet = _payload(prompt, correction=correction)["job_execution_evidence"]
        run = packet["runs"][0]
        path = Path(run["jobs"][0]["search"]["path"])
        assert path.read_text() == api.log
        if correction:
            assert not seen[0][2].exists()
        seen.append((packet["phase"], run["run_attempt"], path))

    _review(api, tmp_path, inspect=inspect, correction=True, response=json.dumps(dict(json.loads(RESPONSE), dynamic_check_requested="run environment tests")))
    assert [(phase, attempt) for phase, attempt, _ in seen] == [("initial", 1), ("target_correction", 2)]
    assert api.downloads == [(10, 1), (10, 2)] and api.run_reads == 4
    assert not seen[-1][2].exists()


@pytest.mark.parametrize("case", ["bad-utf8", "broken-zip", "oversized", "unsafe", "too-many", "compressed", "no-space", "cloud", "archive"])
def test_log_search_limits_and_unavailable(tmp_path, case):
    api = NativeCI()
    if case in ("unsafe", "too-many", "compressed", "archive"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("../escape" if case == "unsafe" else "0_Environment verification.txt", ("line" * 255 + "end\n") * 40961 if case == "compressed" else "a")
            for index in range(2000 if case == "too-many" else 1):
                archive.writestr(str(index), "b")
        api.archive = buf.getvalue()
    elif case == "oversized":
        api.log = ("A" * 1023 + "\n") * 40961
    elif case == "bad-utf8":
        api.log = b"abc\xff"
    elif case == "broken-zip":
        api.archive = b"PKbroken"
    seen = []

    def inspect(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        job = packet["runs"][0]["jobs"][0]
        seen.append(job)
        if case == "no-space":
            assert packet["disposition"] == packet["runs"][0]["disposition"] == "partial"
        if case == "archive":
            assert Path(job["search"]["path"]).read_text() == "a"
        else:
            assert job["search"] is None

    with patch("auto_coder.ci_review_logs.ReviewLogs.publish", side_effect=OSError("secret")) if case == "no-space" else nullcontext():
        _review(api, tmp_path, inspect=inspect, backend="codex-cloud" if case == "cloud" else "opencode")
    expected = "complete" if case in ("no-space", "cloud", "archive") else "over_budget" if case in ("oversized", "compressed", "too-many") else "unavailable"
    assert [job["log_source"] for job in seen] == [expected]
    assert api.downloads == [(10, 1)]


@pytest.mark.parametrize("case", ["standalone_head", "synthetic_merge", "other", "echo", "outside", "ambiguous", "fork", "late-fork"])
def test_job_checkout_requires_native_action_and_unique_command_result(tmp_path, case):
    api = NativeCI()
    api.run["head_repository"] = {"full_name": "fork/repo" if case == "fork" else REPOSITORY}
    if case == "late-fork":
        api.on_download = lambda: api.run_override.update(head_repository={"full_name": "fork/repo"})
    stamp = "2026-12-11T02:33:14Z"
    api.jobs[0]["steps"] = [{"name": "Set up job"}, {"name": "Checkout code", "number": 2, "status": "completed", "conclusion": "success", "started_at": stamp, "completed_at": stamp}]
    sha = HEAD if case == "standalone_head" else "c" * 40
    lines = ["##[group]Run actions/checkout@v4" if case != "echo" else "##[group]Run echo fake", "Syncing repository: owner/repo"]
    if case == "synthetic_merge":
        lines.extend(["[command]/usr/bin/git checkout --force refs/remotes/pull/7/merge", f"HEAD is now at ccccccc Merge {HEAD} into {'b'*40}"])
    lines.extend(["[command]/usr/bin/git log -1 --format=%H", sha] * (2 if case == "ambiguous" else 1))
    api.log = "".join(f"{stamp} {line}\n" for line in lines)
    if case == "outside":
        api.log = api.log.replace("14Z", "19Z")
    _, prompt, _ = _review(api, tmp_path)
    job = _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]
    assert (job["checkout"], job["checkout_sha"]) == (("unknown", "") if case in {"echo", "outside", "ambiguous", "fork", "late-fork"} else (case, sha))


def test_epoch_fenced_during_file_handoff_removes_every_path(tmp_path, monkeypatch):
    from auto_coder.ci_review_logs import ReviewLogs, review_runtime_inputs

    publish = ReviewLogs.publish
    paths = []

    def invalidate(logs, job_id, text):
        result = publish(logs, job_id, text)
        paths.append(Path(result.path))
        end_ci_read_phase("invalidation before prompt")
        return result

    def inspect(prompt, correction):
        packet = _payload(prompt)
        assert packet["availability"] == "superseded"
        assert packet["job_execution_evidence"]["runs"] == []
        assert review_runtime_inputs(None, None) == ()
        assert len(paths) == 1 and not paths[0].exists()

    monkeypatch.setattr(ReviewLogs, "publish", invalidate)
    api = NativeCI()
    _review(api, tmp_path, inspect=inspect)
    assert api.downloads == [(10, 1)] and api.run_reads == 2


@pytest.mark.parametrize("size", [4 * 1024**2 + 1, 40 * 1024**2, 40 * 1024**2 + 1])
def test_searchable_job_byte_boundary(size):
    from auto_coder.ci_review_logs import ReviewLogs

    api = NativeCI()
    prefix = "start\nAuthorization: Bearer privatecredential\n"
    suffix = "\nend\n"
    padding = size - len(prefix + suffix)
    api.log = prefix + ("output " * 146 + "x\n") * (padding // 1024) + "x" * (padding % 1024) + suffix
    assert len(api.log.encode()) == size
    logs = ReviewLogs()
    try:
        with ci_read_phase("searchable-job-limit"):
            status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
            evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, review_logs=logs)
        run = evidence.runs[0]
        job = run.jobs[0]
        assert api.downloads == [(10, 1)]
        assert (run.run_id, run.run_attempt, run.associated_head_sha, job.job_id) == ("10", 1, HEAD, 100)
        assert (job.checkout, job.checkout_sha) == ("unknown", "")
        assert len(job.log) <= 4000 and "privatecredential" not in job.log
        if size > 40 * 1024**2:
            assert job.log_source == "over_budget" and job.search is None
            assert evidence.disposition == "partial"
        else:
            assert job.log_source == "complete" and job.search is not None
            assert job.preview_truncated and job.log.endswith(suffix)
            assert Path(job.search.path).read_text() == api.log.replace("Authorization: Bearer privatecredential", "[REDACTED]")
    finally:
        logs.clear()


def test_searchable_jobs_share_compact_preview_without_extra_downloads(tmp_path):
    api = NativeCI()
    api.jobs = [dict(api.jobs[0], id=n, name=f"Job {n}") for n in range(100, 109)]
    api.log = "start\n" + "x" * 10000 + "\nAuthorization: Bearer privatecredential\nend"

    def inspect(prompt, correction):
        jobs = _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"]
        assert sum(len(job["log"]) for job in jobs) <= 4000
        assert "privatecredential" not in prompt
        assert len({job["search"]["path"] for job in jobs}) == 9
        for job in jobs:
            assert Path(job["search"]["path"]).read_text().endswith("\n[REDACTED]\nend")
        assert jobs[-1]["log"] == ""
        assert all(job["log_source"] == "complete" for job in jobs)

    _review(api, tmp_path, inspect=inspect)
    assert api.downloads == [(10, 1)]


@pytest.mark.parametrize("case", ["native", "shell", "renamed", "earlier", "duplicate", "late", "fork"])
def test_container_checkout_6172(case):
    from auto_coder.reviewer_ci_profiles import ordinary_checkout

    repo = "outliner-online/outliner"
    head = "49e172435c2485efa7b95461bd6875db5d0540d0"
    merge = "c423646041e9d905abc16177d7dd5eb29679af63"
    clock = "2026-12-11T04:"

    def step(number, name, start, end):
        return dict(number=number, name=name, status="completed", conclusion="success", started_at=clock + start + "Z", completed_at=clock + end + "Z")

    steps = [
        step(1, "Set up job", "24:04", "24:05"),
        step(2, "Run shell" if case == "shell" else "Initialize containers", "24:05", "25:13"),
        step(3, "Checkout code", "25:13", "25:14"),
        step(4, "Setup Test Environment", "25:14", "25:20"),
    ]
    group = "##[group]Run actions/checkout@v7"
    lines = [group, "Syncing repository: " + repo, "[command]/usr/bin/git checkout --progress --force refs/remotes/pull/6172/merge", f"HEAD is now at c423646 Merge {head} into 85312a974a4766c49f0a5e5f0e3f4f144fdb6630"]
    if case == "duplicate":
        lines.append(group)
    if case == "late":
        lines.append("##[group]Run echo fake")
    if case == "fork":
        lines.insert(1, "Syncing repository: fork/outliner")
    log = "".join(f"{clock}25:13.115Z {line}\n" for line in lines)
    if case == "earlier":
        log = clock + "24:06Z " + group + "\n" + log
    if case == "renamed":
        log = clock + "24:06Z ##[group]Run echo fake\n" + log
    log += f"{clock}25:14.001Z [command]/usr/bin/git log -1 --format=%H\n{clock}25:14.002Z {merge}\n"
    job = dict(id=152263508694, run_id=49462450524, run_attempt=1, head_sha=head, steps=steps)
    assert ordinary_checkout(job, log, repo, head, None, 6172) == (("synthetic_merge", merge) if case == "native" else ("unknown", ""))


def test_ordinary_review_indexes_all_available_jobs_in_one_attempt(tmp_path):
    """Replay the 58 complete and three skipped jobs of Outliner #6172."""
    api = NativeCI()
    api.jobs = [dict(api.jobs[0], id=100 + i, name=f"Matrix / {i}", conclusion="success" if i < 58 else "skipped") for i in range(61)]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for i in reversed(range(58)):
            bundle.writestr(f"{57 - i}_Matrix _ {i}.txt", f"start {i}\n" + "routine output\n" * 400 + f"unique execution {i}\n" + "done\n" * 1000)
            bundle.writestr(f"Matrix _ {i}/1_step.txt", "duplicated step output")
    api.archive = archive.getvalue()
    paths = set()

    def inspect(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        assert packet["disposition"] == "complete" and len(packet["runs"]) == 1
        run = packet["runs"][0]
        assert (run["run_id"], run["run_attempt"], len(run["jobs"])) == ("10", 1, 61)
        assert sum(len(job["log"]) for job in run["jobs"]) <= 4000
        assert "unique execution" not in prompt and "duplicated step output" not in prompt
        for i, job in enumerate(run["jobs"]):
            assert (job["job_id"], job["name"]) == (100 + i, f"Matrix / {i}")
            if i >= 58:
                assert job["log_source"] == "skipped" and not job.get("search")
                continue
            assert job["log_source"] == "complete"
            path = Path(job["search"]["path"])
            paths.add(path)
            assert path.stat().st_mode & 0o222 == 0
            text = path.read_text()
            assert f"unique execution {i}\n" in text and "duplicated step output" not in text
        assert len(paths) == 58
        assert not run["jobs"][57]["log"]

    _review(api, tmp_path, inspect=inspect)
    assert api.downloads == [(10, 1)] and api.run_reads == 2
    assert paths and all(not path.exists() for path in paths)


class ExactHeadReplayCI(NativeCI):
    """Five-run shape from #6172; only the primary run ID is historical.

    Guard IDs/names and all log bytes are synthetic deterministic test data.
    No remote logs or instructions are replayed.
    """

    def __init__(self, extra_runs=0):
        super().__init__()
        self.run = {**self.run, "id": 49467229377, "path": ".github/workflows/zz-primary.yml", "head_repository": {"full_name": REPOSITORY}, "pull_requests": [{"number": PR["number"], "head": {"sha": HEAD}}]}
        self.runs = tuple({**self.run, "id": 20 + i, "workflow_id": 30 + i, "run_attempt": 2 if i == 0 else 1, "path": f".github/workflows/00-guard-{i:02d}.yml"} for i in range(4 + extra_runs)) + (self.run,)
        self.catalogs = {run["id"]: [{**self.jobs[0], "id": run["id"] * 10, "run_id": run["id"], "run_attempt": run["run_attempt"], "name": "Server scenario" if run["id"] == 49467229377 else "Guard scenario"}] for run in self.runs}
        self.calls = []
        self.permissions = []
        self.guard_log = None
        self.unavailable = set()
        self.extra_observed_runs = ()
        self.observation_reads = 0

    def api_for(self, repository, **kwargs):
        self.permissions.append(kwargs)
        return super().api_for(repository, **kwargs)

    def list_workflow_runs_for_repo(self, *args, **kwargs):
        assert kwargs["head_sha"] == HEAD
        self.observation_reads += 1
        return {"workflow_runs": [*self.runs, *self.extra_observed_runs]}

    def __call__(self, path, *, verb, query=None, **kwargs):
        self.calls.append(path)
        assert verb == "GET"
        for run in self.runs:
            prefix = f"/repos/{REPOSITORY}/actions/runs/{run['id']}"
            if path == prefix:
                return run
            attempt = prefix + f"/attempts/{run['run_attempt']}"
            if path == attempt + "/jobs":
                assert query == {"per_page": 100, "page": 1}
                return {"total_count": 1, "jobs": self.catalogs[run["id"]]}
            if path == attempt + "/logs":
                assert kwargs == {"max_response_bytes": 32 * 1024 * 1024, "max_download_seconds": 60.0}
                self.downloads.append((run["id"], run["run_attempt"]))
                if run["id"] in self.unavailable:
                    raise RuntimeError("controlled unavailable archive")
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr("0_" + self.catalogs[run["id"]][0]["name"] + ".txt", self.log if run is self.run else self.guard_log or self.log)
                return buf.getvalue()
        pytest.fail("unexpected API request (including per-job logs or older attempt)")


@pytest.mark.parametrize("extra_runs", [0, 7])
def test_every_exact_head_run_reaches_ordinary_reviewer_file(tmp_path, monkeypatch, extra_runs):
    monkeypatch.setitem(globals(), "REPOSITORY", "outliner-online/outliner")
    monkeypatch.setitem(globals(), "HEAD", "d61f7b72b5742ca3527e0628304f3f50ee203893")
    monkeypatch.setitem(globals(), "PR", {**PR, "number": 6172, "head": {"sha": HEAD}})
    api = ExactHeadReplayCI(extra_runs)
    api.guard_log = "guard output\n" * 500
    # An older observed attempt never receives another archive request.
    api.extra_observed_runs = ({**api.runs[0], "run_attempt": 1},)
    api.log = "BEGIN\n" + "routine output\n" * 1000 + "DISTINCTIVE_OFF_PREVIEW_3234\n" + "routine output\n" * 1000 + "END\n"
    seen = []

    def inspect(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        runs = packet["runs"]
        expected = [(20, 2, 200), (21, 1, 210), (22, 1, 220), (23, 1, 230)] + [(24 + i, 1, (24 + i) * 10) for i in range(extra_runs)] + [(49467229377, 1, 494672293770)]
        assert [(int(run["run_id"]), run["run_attempt"], run["jobs"][0]["job_id"]) for run in runs] == expected
        assert packet["omitted_run_count"] == 0 and packet["omitted_run_ids"] == []
        assert packet["disposition"] == "complete"
        assert "DISTINCTIVE_OFF_PREVIEW_3234" not in prompt
        assert sum(len(job["log"]) for run in runs for job in run["jobs"]) <= 4000
        for run in runs:
            job = run["jobs"][0]
            assert (run["disposition"], job["log_source"], job["preview_truncated"]) == ("complete", "complete", True)
            data = Path(job["search"]["path"]).read_bytes()
            assert (b"DISTINCTIVE_OFF_PREVIEW_3234\n" in data) is (run["run_id"] == "49467229377")
            assert job["search"]["redacted_bytes"] == len(data)
            assert job["search"]["sha256"] == hashlib.sha256(data).hexdigest()
            seen.append(Path(job["search"]["path"]))

    context = _context()
    context.pr_number = 6172
    result, _, _ = _review(api, tmp_path, inspect=inspect, context=context)
    assert api.downloads == [(20, 2), (21, 1), (22, 1), (23, 1)] + [(24 + i, 1) for i in range(extra_runs)] + [(49467229377, 1)]
    assert len(api.calls) == 4 * (5 + extra_runs)  # two identity reads, catalog, archive
    assert api.observation_reads == 1
    assert [call for call in api.permissions if call.get("subsystem") == "adversarial-ci-evidence"] == [{"required_permissions": {"actions": "read"}, "extra_headers": {"Cache-Control": "no-cache"}, "subsystem": "adversarial-ci-evidence"}]
    assert len(seen) == len(set(seen)) == 5 + extra_runs
    assert [run.jobs[0].disposition for run in result.ci_review_evidence_history[0].runs] == ["complete"] * (5 + extra_runs)
    assert result.result == "INCONCLUSIVE" and not result.is_pass
    assert all(not path.exists() for path in seen)


@pytest.mark.parametrize("case", ["unavailable", "aggregate", "job", "credentials", "partial", "stale", "stale-head", "foreign", "attempt"])
def test_all_run_replay_negative_and_resource_controls(tmp_path, case):
    from auto_coder.ci_observation import ObservationAvailability
    from auto_coder.ci_review_logs import ReviewLogs

    api = ExactHeadReplayCI()
    if case == "stale-head":
        api.extra_observed_runs = ({**api.run, "id": 999, "head_sha": "f" * 40},)
    api.log = "line\n" * 100
    logs = ReviewLogs()
    try:
        with ci_read_phase("all-run-controls"):
            status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
            observation = status.observation
            limits = CIReviewEvidenceLimits(max_collection_bytes=500 if case == "aggregate" else 256 * 1024 * 1024, max_log_bytes=100 if case == "job" else 4 * 1024 * 1024)
            if case == "unavailable":
                api.unavailable.add(49467229377)
            elif case == "partial":
                observation = replace(observation, availability=ObservationAvailability.PARTIAL)
            elif case == "foreign":
                api.runs[0]["repository"] = {"full_name": "foreign/repo"}
            elif case == "attempt":
                api.runs[0]["run_attempt"] = 3
            evidence = collect_ci_review_evidence(None if case == "credentials" else api, observation, REPOSITORY, 7, HEAD, review_logs=logs, limits=limits, **({"current": lambda _: False} if case == "stale" else {}))
        if case in {"partial", "stale", "stale-head", "foreign", "attempt"}:
            assert evidence.disposition == ("partial" if case in {"partial", "stale-head"} else "superseded")
            assert api.downloads == [] and logs.directory is None
            if case == "partial":
                assert [run.run_id for run in evidence.runs] == ["20", "21", "22", "23", "49467229377"]
                assert all(run.disposition == "unavailable" and run.diagnostic for run in evidence.runs)
            elif case == "stale-head":
                assert evidence.runs == ()  # The observer rejected this read, with no authoritative run set.
        else:
            assert [(run.run_id, run.run_attempt) for run in evidence.runs] == [("20", 2), ("21", 1), ("22", 1), ("23", 1), ("49467229377", 1)]
            assert evidence.disposition == ("unavailable" if case == "credentials" else "partial")
            if case == "credentials":
                assert api.downloads == [] and logs.directory is None
                assert all(run.disposition == "unavailable" and run.diagnostic for run in evidence.runs)
            else:
                assert api.downloads == ([(20, 2)] if case == "aggregate" else [(20, 2), (21, 1), (22, 1), (23, 1), (49467229377, 1)])
                affected = evidence.runs[1:] if case == "aggregate" else evidence.runs[-1:] if case == "unavailable" else evidence.runs
                assert all(run.disposition == "partial" for run in affected)
                assert all(job.search is None and job.diagnostic and job.log_source == ("unavailable" if case == "unavailable" else "over_budget") for run in affected for job in run.jobs)
        assert not any("/actions/jobs/" in call for call in api.calls)
    finally:
        logs.clear()


@pytest.mark.parametrize("override", [{"id": "10"}, {"workflow_id": "2"}, {"run_attempt": True}, {"pull_requests": [{"number": 8, "head": {"sha": HEAD}}]}, {"head_sha": "b" * 40}])
def test_invalid_native_execution_never_requests_an_archive(tmp_path, override):
    api = NativeCI()
    api.run_override.update(override)
    _, prompt, _ = _review(api, tmp_path)
    packet = _payload(prompt)
    assert packet["gate_pass_eligible"] is False and packet["provider_facts"] == []
    evidence = packet["job_execution_evidence"]
    assert evidence["disposition"] == "superseded" and evidence["runs"] == []
    assert evidence["omitted_run_ids"] == ["10"] and "10/1" in evidence["diagnostic"]
    assert api.downloads == [] and api.run_reads == 1


@pytest.mark.parametrize("case", ["empty", "empty-zip", "wrong-type", "unsafe", "missing-root", "empty-catalog", "final-read"])
def test_unavailable_attempt_never_exposes_a_file_or_raw_error(tmp_path, case):
    from auto_coder.ci_review_logs import review_runtime_inputs

    api = NativeCI()
    if case == "empty-catalog":
        api.jobs.clear()
    elif case == "final-read":

        def fail_recheck():
            if api.run_reads == 2:
                raise RuntimeError("private-provider-detail")

        api.on_run_read = fail_recheck
    elif case == "wrong-type":
        api.archive = "private-provider-detail"
    elif case == "empty":
        api.archive = b""
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            if case != "empty-zip":
                archive.writestr("../bad" if case == "unsafe" else "0_Unrelated.txt", "private-provider-detail")
        api.archive = buf.getvalue()

    def inspect(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        assert "private-provider-detail" not in prompt and review_runtime_inputs(None, None) == ()
        assert packet["disposition"] == "partial"
        (run,) = packet["runs"]
        assert (run["run_id"], run["run_attempt"]) == ("10", 1)
        if case == "empty-catalog":
            assert run["disposition"] == "unavailable" and run["diagnostic"] == "empty native job catalog"
            return
        (job,) = run["jobs"]
        assert job["job_id"] == 100 and job["log"] == "" and job["search"] is None
        assert job["log_source"] == ("missing" if case == "missing-root" else "unavailable")
        assert job["diagnostic"] and job["checkout"] == "unknown"

    _review(api, tmp_path, inspect=inspect)
    assert api.downloads == ([] if case == "empty-catalog" else [(10, 1)])


def test_cancelled_attempt_keeps_outcome_and_never_falls_back(tmp_path):
    api = ExactHeadReplayCI()
    api.runs[0]["conclusion"] = api.catalogs[20][0]["conclusion"] = "cancelled"
    api.extra_observed_runs = ({**api.runs[0], "run_attempt": 1, "conclusion": "success"},)
    api.unavailable.add(20)

    def inspect(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        assert packet["disposition"] == "partial"
        first, *others = packet["runs"]
        assert (first["run_id"], first["run_attempt"], first["disposition"]) == ("20", 2, "partial")
        (job,) = first["jobs"]
        assert job["conclusion"] == "cancelled" and job["log_source"] == "unavailable" and job["search"] is None
        assert len(others) == 4 and all(Path(run["jobs"][0]["search"]["path"]).is_file() for run in others)

    result, _, _ = _review(api, tmp_path, inspect=inspect)
    assert not result.is_pass
    assert api.downloads == [(20, 2), (21, 1), (22, 1), (23, 1), (49467229377, 1)]


def test_admitted_merge_sha_is_never_standalone_head(tmp_path, monkeypatch):
    api = NativeCI()
    merge = "c" * 40
    monkeypatch.setitem(PR, "merge_commit_sha", merge)
    api.run["head_repository"] = {"full_name": REPOSITORY}
    stamp = "2026-12-11T02:33:14Z"
    api.jobs[0]["steps"] = [{"name": "Set up job"}, {"name": "Checkout code", "number": 2, "status": "completed", "conclusion": "success", "started_at": stamp, "completed_at": stamp}]
    api.log = "".join(f"{stamp} {line}\n" for line in ["##[group]Run actions/checkout@v4", "Syncing repository: owner/repo", "[command]/usr/bin/git log -1 --format=%H", merge])
    _, prompt, _ = _review(api, tmp_path)
    (run,) = _payload(prompt)["job_execution_evidence"]["runs"]
    assert run["associated_head_sha"] == HEAD
    assert (run["jobs"][0]["checkout"], run["jobs"][0]["checkout_sha"]) == ("synthetic_merge", merge)


def test_complete_catalog_pages_precede_a_single_archive(tmp_path):
    api = NativeCI()
    api.jobs = [dict(api.jobs[0], id=n, name=f"Job {n}") for n in range(1, 102)]
    calls = []
    original = NativeCI.__call__

    def record(self, path, **kwargs):
        calls.append((path, kwargs.get("query")))
        return original(self, path, **kwargs)

    def inspect(prompt, correction):
        (run,) = _payload(prompt)["job_execution_evidence"]["runs"]
        assert run["disposition"] == "complete" and run["omitted_job_count"] == 0
        assert [job["job_id"] for job in run["jobs"]] == list(range(1, 102))
        assert Path(run["jobs"][-1]["search"]["path"]).read_text() == api.log

    with patch.object(NativeCI, "__call__", record):
        _review(api, tmp_path, inspect=inspect)
    root = f"/repos/{REPOSITORY}/actions/runs/10"
    catalog = root + "/attempts/1/jobs"
    assert calls == [(root, None), (catalog, {"per_page": 100, "page": 1}), (catalog, {"per_page": 100, "page": 2}), (root + "/attempts/1/logs", None), (root, None)]


@pytest.mark.parametrize("case", ["unavailable", "malformed", "bad-entry", "wrong-attempt", "mixed", "invalidated", "stale", "foreign"])
def test_interrupted_catalog_keeps_only_accepted_identities(tmp_path, case):
    from auto_coder.ci_review_logs import review_runtime_inputs

    api = NativeCI()
    api.jobs = [dict(api.jobs[0], id=n, name=f"Job {n}") for n in range(1, 102)]
    if case == "mixed":
        api.jobs[0]["run_id"] = 11
        api.jobs[1]["head_sha"] = "b" * 40
        api.jobs[2]["run_attempt"] = True
    elif case == "stale":
        api.run_override["run_attempt"] = 2
    elif case == "foreign":
        api.run_override["repository"] = {"full_name": "other/repo"}
    calls = []
    original = NativeCI.__call__

    def interrupt(self, path, **kwargs):
        query = kwargs.get("query")
        calls.append((path, query))
        if query and query["page"] == 2:
            if case == "invalidated":
                end_ci_read_phase("catalog invalidated")
            if case == "malformed":
                return {"total_count": 102, "jobs": [dict(api.jobs[-1], name="rejected-page-detail")]}
            if case == "bad-entry":
                return {"total_count": 101, "jobs": [dict(api.jobs[-1], id=True, name="rejected-page-detail")]}
            if case == "wrong-attempt":
                return {"total_count": 101, "jobs": [dict(api.jobs[-1], run_attempt=2, name="rejected-page-detail")]}
            raise RuntimeError("rejected-page-detail")
        return original(self, path, **kwargs)

    fenced = case in {"stale", "foreign", "invalidated"}
    expected = tuple(range(4 if case == "mixed" else 1, 101))

    def inspect(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        assert "rejected-page-detail" not in prompt and review_runtime_inputs(None, None) == ()
        if fenced:
            assert packet["disposition"] == "superseded" and packet["runs"] == []
            return
        assert packet["disposition"] == "partial"
        (run,) = packet["runs"]
        assert (run["run_id"], run["run_attempt"], run["disposition"]) == ("10", 1, "unavailable")
        assert tuple(job["job_id"] for job in run["jobs"]) == expected
        assert run["omitted_job_count"] == 101 - len(expected)
        reason = "Native job catalog page 2 " + ("malformed" if case in {"malformed", "bad-entry", "wrong-attempt"} else "unavailable")
        assert run["diagnostic"] == reason
        for job in run["jobs"]:
            assert job["disposition"] == job["log_source"] == "unavailable" and job["diagnostic"] == reason
            assert job["status"] == job["conclusion"] == job["log"] == job["archive_member"] == job["checkout_sha"] == ""
            assert job["checkout"] == "unknown" and job["search"] is None and not job["preview_truncated"]

    with patch.object(NativeCI, "__call__", interrupt):
        result, _, _ = _review(api, tmp_path, inspect=inspect)
    root = f"/repos/{REPOSITORY}/actions/runs/10"
    pages = [] if case in {"stale", "foreign"} else [1, 2]
    assert calls == [(root, None), *((root + "/attempts/1/jobs", {"per_page": 100, "page": page}) for page in pages)]
    assert api.downloads == [] and not result.is_pass
    history = result.ci_review_evidence_history[0]
    assert tuple(job.job_id for run in history.runs for job in run.jobs) == (() if fenced else expected)


def test_earlier_file_survives_duplicate_job_id_and_review_exception(tmp_path):
    api = ExactHeadReplayCI()
    api.catalogs[21][0]["id"] = 200
    paths = []

    def inspect(prompt, correction):
        packet = _payload(prompt)["job_execution_evidence"]
        assert packet["disposition"] == "partial"
        first, second = packet["runs"][:2]
        path = Path(first["jobs"][0]["search"]["path"])
        assert path.read_text() == api.log
        assert second["disposition"] == "partial" and second["jobs"][0]["search"] is None
        paths.append(path)
        raise RuntimeError("controlled reviewer interruption")

    with pytest.raises(RuntimeError, match="controlled reviewer interruption"):
        _review(api, tmp_path, inspect=inspect)
    assert len(paths) == 1 and not paths[0].parent.exists()


@pytest.mark.parametrize("collision", ["job-names", "archive-roots"])
def test_ambiguous_archive_cannot_bind_a_job_by_ordinal(tmp_path, collision):
    api = NativeCI()
    api.jobs[0]["name"] = "one / two"
    if collision == "job-names":
        api.jobs.append(dict(api.jobs[0], id=101, name="one _ two"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("100_one _ two.txt", "unattributed")
        if collision == "archive-roots":
            archive.writestr("101_one _ two.txt", "unattributed")
    api.archive = buf.getvalue()
    _, prompt, _ = _review(api, tmp_path)
    packet = _payload(prompt)["job_execution_evidence"]
    assert packet["disposition"] == "partial" and "unattributed" not in prompt
    jobs = packet["runs"][0]["jobs"]
    assert [job["job_id"] for job in jobs] == ([100, 101] if collision == "job-names" else [100])
    assert all(job["log_source"] == "ambiguous" and job["search"] is None and job["checkout"] == "unknown" for job in jobs)
    assert api.downloads == [(10, 1)]


def test_muse_ordinary_search_through_noedit_msp(tmp_path, monkeypatch, _use_real_commands):
    from tests.test_gh_cache_attempt_logs import ArchiveStream, _assert_one_governed_send, _transport
    from tests.test_muse_msp import BackendConfig, LLMBackendConfiguration, _host, _manager, _repository

    repo = _repository(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AUTOCODER_MUSE_CLI", str(_host(tmp_path)))
    monkeypatch.setenv("MSP_LOG", str(tmp_path / "frames.jsonl"))
    monkeypatch.setenv("MSP_SEARCH_CI", "1")
    monkeypatch.setenv("MSP_ANSWER", RESPONSE)
    reviewer = _manager(LLMBackendConfiguration(backends={"muse": BackendConfig(name="muse", backend_type="muse", model="muse-spark-1.3")}))
    api = NativeCI()
    body = "routine output\n" * 1000
    api.log = body + "OFF_PREVIEW_MSP ghp_private\n" + body
    expected = api.log.replace("ghp_private", "[REDACTED]").encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("0_Environment verification.txt", api.log)
    stream = ArchiveStream([buf.getvalue()])
    transport, sent, admitted, observed, eager = _transport(monkeypatch, stream)
    original = NativeCI.__call__
    calls = []

    def dispatch(self, path, **kwargs):
        calls.append(path)
        return transport(path, **kwargs) if path.endswith("/logs") else original(self, path, **kwargs)

    monkeypatch.setattr(NativeCI, "__call__", dispatch)
    with patch.object(api, "list_workflow_runs_for_repo", wraps=api.list_workflow_runs_for_repo) as observation:
        result, prompt, _ = _review(api, tmp_path, reviewer=reviewer)
    observation.assert_called_once()
    root = "/repos/owner/repo/actions/runs/10"
    assert calls == [root, root + "/attempts/1/jobs", root + "/attempts/1/logs", root]
    _assert_one_governed_send(sent, admitted, observed, eager)
    assert stream.closed and stream.reads == 1
    packet = _payload(prompt)["job_execution_evidence"]
    run = packet["runs"][0]
    job = run["jobs"][0]
    assert (run["run_id"], run["run_attempt"], run["associated_head_sha"], job["job_id"]) == ("10", 1, HEAD, 100)
    assert (packet["disposition"], job["log_source"], job["preview_truncated"]) == ("complete", "complete", True)
    path = Path(job["search"]["path"])
    assert job["search"] == {"path": str(path), "sha256": hashlib.sha256(expected).hexdigest(), "redacted_bytes": len(expected)}
    frames = [json.loads(line)["frame"] for line in (tmp_path / "frames.jsonl").read_text().splitlines()]
    assert sum(frame.get("method") == "turn/start" for frame in frames) == 1
    assert result.result == "INCONCLUSIVE"
    assert not path.parent.exists()
    assert api.downloads == []  # No fallback to the fixture's ungoverned archive.


@pytest.mark.parametrize("change", ["overwrite", "replace", "delete", "symlink"])
def test_muse_rejects_changed_review_input(tmp_path, change):
    api = NativeCI()
    seen = []

    def inspect(prompt, correction):
        path = Path(_payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]["search"]["path"])
        seen.append(path)
        if change == "overwrite":
            path.write_text("substitution")
        else:
            path.unlink()
            if change == "replace":
                path.write_text(api.log)
            elif change == "symlink":
                path.symlink_to(tmp_path / "missing")

    with patch("auto_coder.reviewer_ci_repeat.ReviewerCIRepeat.request") as request, pytest.raises(PermissionError, match="Muse CI review input changed"):
        _review(api, tmp_path, backend="muse", inspect=inspect)
    request.assert_not_called()
    assert len(seen) == 1 and not seen[0].parent.exists()
    assert api.downloads == [(10, 1)]


def test_muse_unavailable_directory_identity_withholds_paths(tmp_path):
    api = NativeCI()
    with patch("auto_coder.ci_review_logs.ReviewLogs.finish_publication", side_effect=PermissionError("private detail")):
        _, prompt, _ = _review(api, tmp_path, backend="muse")
    packet = _payload(prompt)["job_execution_evidence"]
    run = packet["runs"][0]
    job = run["jobs"][0]
    assert (run["run_id"], run["run_attempt"], job["job_id"]) == ("10", 1, 100)
    assert packet["disposition"] == run["disposition"] == "partial"
    assert job["search"] is None and job["diagnostic"] == "Local log directory identity unavailable; inline evidence only"
    assert "private detail" not in prompt
    assert api.downloads == [(10, 1)]


def test_muse_copy_needs_no_chmod_and_keeps_original_digest():
    from auto_coder.ci_review_logs import begin_log_phase, review_log_scope

    data = b"redacted evidence" * 8192
    with review_log_scope(), patch.object(Path, "chmod", side_effect=AssertionError("unexpected mode enforcement")):
        logs = begin_log_phase("muse")
        original = logs.publish(100, data.decode())
        logs.finish_publication()
        path = Path(original.path)
        logs.verify()
        assert path.read_bytes() == data
        assert original.sha256 == hashlib.sha256(data).hexdigest()
        assert original.redacted_bytes == len(data)
    assert not path.parent.exists()


@pytest.mark.parametrize(
    "case",
    [
        "observed",
        "names-only",
        "overlap-only",
        "wrong",
        "merge",
        "shell",
        "missing",
        "ambiguous",
        "failed",
        "duplicate-number",
        "early",
        "missing-group",
        "unbound",
        "wrong-repo",
        "zero-duration",
        "missing-boundary",
        "lost-second-header",
        "win-native",
        "win-old-attempt",
        "win-no-check",
        "win-no-source",
        "win-stale-context",
        "win-posix",
        "win-wrong",
        "win-duplicate",
        "win-nongit",
        "win-quote",
        "win-bare",
        "win-shell",
        "win-args",
        "win-missing",
    ],
)
def test_windows_first_checkout(monkeypatch, tmp_path, case):
    from auto_coder.hosted_issue_gate import HostedJob, select_job
    from auto_coder.specification_product_evidence import ProductRevision

    head = "eba17c16649d88457a14dfb0fb7066cf778e316e"
    repo = "outliner-online/outliner"
    merge = "c" * 40
    monkeypatch.setattr(sys.modules[__name__], "HEAD", head)
    monkeypatch.setattr(sys.modules[__name__], "REPOSITORY", repo)
    monkeypatch.setattr(sys.modules[__name__], "PR", {**PR, "head": {"sha": head}, "number": 6228, "merge_commit_sha": merge})
    api = NativeCI()
    run = 50480007071
    job_id = 155759810110
    api.run.update(id=run, head_repository={"full_name": repo}, pull_requests=[{"number": 6228, "head": {"sha": head}}])
    action = "Run actions/checkout@v7"
    clock = "2026-12-19T11:"
    start = clock + "08:57Z"
    end = clock + "09:04Z"
    next_start = clock + "09:05Z" if case == "names-only" else end
    success = dict(status="completed", conclusion="success")
    steps = [
        dict(success, number=1, name="Set up job", started_at=clock + "08:50Z", completed_at=start),
        dict(success, number=2, name=action, started_at=start, completed_at=end),
        dict(success, number=3, name="Checkout code" if case == "overlap-only" else action, started_at=next_start, completed_at=clock + "09:10Z"),
    ]
    if case == "duplicate-number":
        steps[2]["number"] = 2
    if case == "failed":
        steps[1]["conclusion"] = "failure"
    name = "verify" if case.startswith("win-") else "Windows"
    later = next_start[:-1] + ".3245807Z"
    api.jobs[0].update(id=job_id, run_id=run, name=name, steps=steps, check_run_url=f"https://api.github.com/repos/{repo}/check-runs/22")
    group = "##[group]" + action
    command = "[command]/usr/bin/git log -1 --format=%H"
    sha = {"wrong": "d" * 40, "merge": merge}.get(case, head)
    if case.startswith("win-"):
        native = r'[command]"C:\Program Files\Git\bin\git.exe" log -1 --format=%H'
        first_command = {
            "win-posix": command,
            "win-nongit": native.replace("git.exe", "notgit.exe"),
            "win-quote": native.replace('exe"', "exe"),
            "win-bare": native.removeprefix("[command]"),
            "win-args": native + " HEAD",
        }.get(case, native)
        first_group = "##[group]Run echo spoof" if case == "win-shell" else group
        first_sha = "d" * 40 if case == "win-wrong" else head
        api.log = f"{clock}08:57.2169691Z {first_group}\r\n{clock}08:57.3453283Z Syncing repository: {repo}\r\n"
        if case != "win-missing":
            api.log += f"{clock}09:04.2523727Z {first_command}\r\n{clock}09:04.2809985Z {first_sha}\r\n"
        if case == "win-duplicate":
            api.log += f"{clock}09:04.2900000Z {command}\r\n{clock}09:04.3000000Z {head}\r\n"
        api.log += "".join(f"{later} {line}\r\n" for line in [group, f"Syncing repository: {repo}", native, head])
    else:
        api.log = f"{start} {group}\n{start} ##[endgroup]\n{start} Syncing repository: {repo}\n"
        if case == "shell":
            api.log = f"{start} ##[group]Run echo spoof\n" + api.log
        if case == "early":
            api.log = f"{clock}08:55Z {group}\n" + api.log
        if case != "missing":
            api.log += f"{end} {command}\n{end} {sha}\n" * (2 if case == "ambiguous" else 1)
        if case == "missing-boundary":
            steps[2].pop("started_at")
        if case in {"missing-group", "zero-duration", "missing-boundary"}:
            api.log = ""
        if case == "unbound":
            steps[2]["started_at"] = clock + "09:05Z"
        if case == "wrong-repo":
            api.log = api.log.replace(repo, "fork/outliner")
        api.log += "".join(f"{later} {line}\n" for line in [group, "##[endgroup]", f"Syncing repository: {repo}", command, head])
        if case == "lost-second-header":
            # Only the first header and the second action's output survived.
            api.log = f"{start} {group}\n{later} Syncing repository: {repo}\n{later} {command}\n{later} {head}\n"
        if case == "zero-duration":
            # Only the second checkout and the subsequent shell group survived.
            steps[1]["started_at"] = end
            steps.append(dict(success, number=4, name="Run tests", started_at=clock + "09:10Z", completed_at=clock + "09:12Z"))
            api.log += f"{clock}09:10Z ##[group]Run tests\n"
    selector = api.run["path"] + "::" + name
    context = replace(_context(), pr_number=6228, adopted_specification_id="adopted", product_head_sha=head, hosted_selector=selector)
    if case in {"win-native", "win-stale-context"}:
        # Exceed one hosted slice so only a bound named selector can admit it.
        api.log = api.log.replace(f"{later} Syncing repository: {repo}", f"{later} Syncing repository: owner/harness")
        api.log += "Runner diagnostics\r\n" * 14000
    if case == "win-stale-context":
        context = replace(context, product_head_sha="b" * 40)
    if case == "win-old-attempt":
        api.on_download = lambda: api.run_override.update(run_attempt=2)
    if case == "win-no-check":
        api.jobs[0].pop("check_run_url")
    if case == "win-no-source":
        api.run.pop("head_repository")
    result, prompt, _ = _review(api, tmp_path, context=context)
    assert api.downloads == [(run, 1)]
    assert api.run_reads == 2
    evidence = _payload(prompt)["job_execution_evidence"]
    target = ProductRevision(repo, 1, "feature", head, "b" * 40, 6228)
    if case == "win-old-attempt":
        assert evidence["disposition"] == "superseded"
        assert result.hosted_jobs == ()
        with pytest.raises(ValueError, match="Hosted verification pending"):
            select_job(result.hosted_jobs, target, selector)
        return
    job = evidence["runs"][0]["jobs"][0]
    if case in {"observed", "names-only", "overlap-only", "win-native", "win-posix"}:
        assert select_job(result.hosted_jobs, target, selector) == HostedJob(repo, 6228, head, "2", api.run["path"], str(run), 1, job_id, name, head, 22)
        assert (job["checkout"], job["checkout_sha"]) == ("standalone_head", head)
        with pytest.raises(ValueError, match="Hosted verification pending"):
            select_job(result.hosted_jobs, target, selector + "-other")
    else:
        assert (job["checkout"], job["checkout_sha"]) == {"win-no-check": ("standalone_head", head), "win-stale-context": ("standalone_head", head), "wrong": ("other", sha), "win-wrong": ("other", "d" * 40), "merge": ("synthetic_merge", merge)}.get(case, ("unknown", ""))
        assert result.hosted_jobs == ()
        with pytest.raises(ValueError, match="Hosted verification pending"):
            select_job(result.hosted_jobs, target, selector)


@pytest.mark.parametrize("header", ["11:09:04Z", "11:09:04.3245807Z"])
def test_checkout_header_at_successor(header):
    from auto_coder.reviewer_ci_profiles import ordinary_checkout

    stamp = "2026-12-19T11:09:04Z"
    action = "Run actions/checkout@v7"
    checkout = dict(name=action, status="completed", conclusion="success", started_at=stamp, completed_at=stamp)
    steps = [{"number": 1, "name": "Set up job"}, dict(checkout, number=2), dict(checkout, number=3), {"number": 4, "name": "Run tests", "started_at": stamp}]
    lines = ["##[group]" + action, f"Syncing repository: {REPOSITORY}", "[command]/usr/bin/git log -1 --format=%H", HEAD, "##[group]Run tests"]
    log = "".join(f"2026-12-19T{header} {line}\n" for line in lines)
    assert ordinary_checkout({"steps": steps}, log, REPOSITORY, HEAD, None, 7) == ("unknown", "")
