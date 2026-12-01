"""GitHub deadline annotations cross the real CI repair admission boundary."""

from __future__ import annotations

import json
from copy import deepcopy
from unittest.mock import patch

import pytest

from auto_coder.ci_observation import CheckObservation, CIConclusion
from auto_coder.ci_repair_authority import current_ci_failure_authority
from auto_coder.ci_repair_feedback import build_ci_repair_feedback
from auto_coder.github_ci_observer import fence_active_ci_observations
from tests.test_ci_cancellation_repair_authority import _HEAD, _POLICY, _REPOSITORY, NativeRepairAPI

pytestmark = pytest.mark.pr_repair_contract


class TimeoutRepairAPI(NativeRepairAPI):
    """Control REST responses while retaining all production evidence readers."""

    def __init__(self, *, independent_failure: bool = False):
        super().__init__(independent_failure=independent_failure, conclusion="cancelled")
        self.jobs[1]["conclusion"] = "success"
        self.jobs[-1]["conclusion"] = "success"
        self.annotations = [{"annotation_level": "failure", "path": ".github", "start_line": 1, "end_line": 1, "message": "The job has exceeded the maximum execution time of 30m0s"}]
        self.check_changes: dict = {}
        self.annotation_error = False
        self.fence_on_annotation = False
        self.change_head_on_annotation = False
        self.close_on_annotation = False
        self.new_run_on_jobs = False
        self.new_attempt_on_jobs = False
        self.new_run: dict | None = None

    def __call__(self, path: str, *, verb: str, query: dict | None = None):
        assert verb == "GET", "Timeout admission must remain read-only"
        if path == f"/repos/{_REPOSITORY}/check-runs/101":
            self.requests.append(path)
            return {
                "id": 101,
                "app": {"id": 15368, "slug": "github-actions"},
                "head_sha": _HEAD,
                "status": "completed",
                "conclusion": "cancelled",
                "details_url": f"https://github.com/{_REPOSITORY}/actions/runs/300/job/1",
                "output": {"annotations_count": len(self.annotations)},
                **self.check_changes,
            }
        if path == f"/repos/{_REPOSITORY}/check-runs/101/annotations":
            self.requests.append(path)
            assert query == {"per_page": 100, "page": 1}
            if self.annotation_error:
                raise RuntimeError("controlled optional annotation outage")
            if self.fence_on_annotation:
                fence_active_ci_observations("timeout-annotation-read")
            if self.change_head_on_annotation:
                self.pr["head"]["sha"] = "b" * 40
            if self.close_on_annotation:
                self.pr["state"] = "closed"
            return deepcopy(self.annotations)
        if path == f"/repos/{_REPOSITORY}/actions/runs":
            self.requests.append(path)
            rows = [deepcopy(self.run)]
            if self.new_run is not None:
                rows.append(deepcopy(self.new_run))
            return {"total_count": len(rows), "workflow_runs": rows}
        result = super().__call__(path, verb=verb, query=query)
        if path == f"/repos/{_REPOSITORY}/actions/runs/300/attempts/1/jobs":
            if self.new_run_on_jobs:
                self.new_run = {**self.run, "id": 301, "run_number": 4, "status": "in_progress", "conclusion": None}
            if self.new_attempt_on_jobs:
                self.detail_attempt = 2
        return result


def _admit(api, *, configured=False):
    return current_ci_failure_authority(api.client(), _REPOSITORY, 7, _HEAD, recovery_policies=(_POLICY,) if configured else ())


@pytest.mark.parametrize("configured", [False, True])
def test_exact_cancelled_job_deadline_admits_repair_and_preserves_native_merge_result(configured):
    api = TimeoutRepairAPI()
    with patch("auto_coder.ci_repair_authority.get_ghapi_client", return_value=api):
        with _admit(api, configured=configured) as authority:
            assert authority.allowed, authority.reason
            assert authority.failure_identities == ("check:15368:101",)
            assert authority.snapshot is not None
            fact = next(fact for fact in authority.snapshot.facts if isinstance(fact, CheckObservation) and fact.execution.check_id == "101")
            assert fact.conclusion is CIConclusion.CANCELLED
            assert (fact.execution.run_id, fact.execution.attempt, fact.timeout_job_id, fact.job_timeout_seconds) == ("300", 1, 1, 1800)
            evidence = json.loads(build_ci_repair_feedback(authority).evidence_json)
            diagnostic = next(row for row in evidence["facts"] if row["identity"] == "check:15368:101")
            assert diagnostic["conclusion"] == "cancelled" and diagnostic["repair_trigger"] is True
            assert diagnostic["repair_reason"] == "GitHub job exceeded maximum execution time (1800 seconds)"
            assert (diagnostic["run_id"], diagnostic["attempt"], diagnostic["job_id"]) == ("300", 1, 1)


@pytest.mark.parametrize("change", ["ordinary-cancel", "elapsed-only", "log-prefix", "wrong-path", "warning", "other-line", "other-app", "wrong-check", "foreign-run", "missing-annotations", "partial-annotations", "annotation-outage", "stale-check", "stale-attempt", "wrong-job-check"])
def test_unproven_or_stale_cancelled_results_never_authorize_repair(change):
    api = TimeoutRepairAPI()
    if change in {"ordinary-cancel", "elapsed-only"}:
        api.annotations[0]["message"] = "The operation was canceled."
        api.jobs[0].update(started_at="2026-11-30T11:01:30Z", completed_at="2026-11-30T11:31:48Z")
    elif change == "log-prefix":
        api.annotations[0]["message"] = "Test output: " + api.annotations[0]["message"]
    elif change == "wrong-path":
        api.annotations[0]["path"] = "tests/example.py"
    elif change == "warning":
        api.annotations[0]["annotation_level"] = "warning"
    elif change == "other-line":
        api.annotations[0].update(start_line=14, end_line=14)
    elif change == "other-app":
        api.check_changes["app"] = {"id": 15368, "slug": "external-ci"}
    elif change == "wrong-check":
        api.check_changes["id"] = 999
    elif change == "foreign-run":
        api.check_changes["details_url"] = "https://github.com/other/repo/actions/runs/300/job/1"
    elif change == "missing-annotations":
        api.check_changes["output"] = {}
    elif change == "partial-annotations":
        api.check_changes["output"] = {"annotations_count": 2}
    elif change == "annotation-outage":
        api.annotation_error = True
    elif change == "stale-check":
        api.check_changes["head_sha"] = "b" * 40
    elif change == "stale-attempt":
        api.detail_attempt = 2
    elif change == "wrong-job-check":
        api.jobs[0]["check_run_url"] = f"https://api.github.com/repos/{_REPOSITORY}/check-runs/999"
    with patch("auto_coder.ci_repair_authority.get_ghapi_client", return_value=api):
        with _admit(api) as authority:
            assert not authority.allowed
            assert authority.failure_identities == ()


@pytest.mark.parametrize("independent_failure", [False, True])
@pytest.mark.parametrize("race", ["webhook", "changed-head", "closed-pr", "new-run", "new-attempt"])
def test_observed_identity_changes_refuse_entire_admission(independent_failure, race):
    api = TimeoutRepairAPI(independent_failure=independent_failure)
    setattr(api, {"webhook": "fence_on_annotation", "changed-head": "change_head_on_annotation", "closed-pr": "close_on_annotation", "new-run": "new_run_on_jobs", "new-attempt": "new_attempt_on_jobs"}[race], True)
    with patch("auto_coder.ci_repair_authority.get_ghapi_client", return_value=api):
        with _admit(api) as authority:
            assert not authority.allowed, authority.reason


def test_unavailable_optional_annotations_preserve_independent_native_failure():
    api = TimeoutRepairAPI(independent_failure=True)
    api.annotation_error = True
    with patch("auto_coder.ci_repair_authority.get_ghapi_client", return_value=api):
        with _admit(api) as authority:
            assert authority.allowed, authority.reason
            assert authority.failure_identities == ("check:15368:104",)
