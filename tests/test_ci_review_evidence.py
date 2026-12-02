import json
from dataclasses import replace
from types import SimpleNamespace

from auto_coder.adversarial_validator import _collect_adversarial_ci_evidence
from auto_coder.ci_observation import CIConclusion, CIObservationSnapshot, ObservationAvailability, ObservationRequest, ObservationSubject, WorkflowExecutionIdentity, WorkflowObservation
from auto_coder.ci_review_evidence import collect_ci_review_evidence, format_ci_review_evidence
from auto_coder.util.github_action import GitHubActionsStatusResult


class NativeAPI:
    def __init__(self, *, run_head: str, attempt: int = 2, log: str = "42 passed\n") -> None:
        self.run_head = run_head
        self.attempt = attempt
        self.log = log
        self.actions = SimpleNamespace(download_job_logs_for_workflow_run=self.download)

    def __call__(self, path: str, verb: str = "GET", query: object = None) -> dict[str, object]:
        if path.endswith(f"/attempts/{self.attempt}"):
            return {
                "id": 10,
                "run_attempt": self.attempt,
                "head_sha": self.run_head,
                "event": "pull_request",
                "path": ".github/workflows/test-source-for-runtime.yml@refs/heads/main",
                "repository": {"full_name": "owner/repo"},
                "pull_requests": [{"number": 7, "head": {"sha": self.run_head}}],
            }
        assert query == {"per_page": 100}
        return {
            "jobs": [
                {
                    "id": 99,
                    "run_id": 10,
                    "run_attempt": self.attempt,
                    "head_sha": self.run_head,
                    "name": "environment tests",
                    "status": "completed",
                    "conclusion": "success",
                }
            ]
        }

    def download(self, **kwargs: object) -> str:
        return self.log


class NativeClient:
    def __init__(self, api: NativeAPI) -> None:
        self.api = api
        self.calls: list[dict[str, object]] = []

    def api_for(self, repository: str, **kwargs: object) -> NativeAPI:
        self.calls.append({"repository": repository, **kwargs})
        return self.api


def snapshot(*, attempt: int = 2, include_old_attempt: bool = False) -> CIObservationSnapshot:
    head = "a" * 40
    facts = [WorkflowObservation(WorkflowExecutionIdentity("1", "10", attempt), CIConclusion.SUCCESS, workflow_path=".github/workflows/test-source-for-runtime.yml")]
    if include_old_attempt:
        facts.insert(0, WorkflowObservation(WorkflowExecutionIdentity("1", "10", 1), CIConclusion.FAILURE, workflow_path=".github/workflows/test-source-for-runtime.yml"))
    return CIObservationSnapshot(
        ObservationSubject("https://api.github.com", "owner/repo", 7, head),
        ObservationRequest("github-actions", "checks+workflows"),
        "cycle-current",
        3,
        ObservationAvailability.KNOWN,
        tuple(facts),
    )


def test_successful_native_log_reaches_production_prompt_evidence_without_semantic_claims() -> None:
    current = snapshot(include_old_attempt=True)
    client = NativeClient(NativeAPI(run_head=current.subject.head_sha, log="scenario completed\nsecret ghp_abcdefghijklmnopqrstuvwxyz123456"))
    status = GitHubActionsStatusResult(success=True, ids=[10], observation=current)

    rendered = json.loads(_collect_adversarial_ci_evidence(status, client, lambda: status))
    native = rendered["native_job_execution"]

    assert native["disposition"] == "complete"
    assert len(native["runs"]) == 1
    assert native["runs"][0]["attempt"] == 2
    assert native["runs"][0]["jobs"][0]["log"].startswith("scenario completed")
    assert "ghp_" not in native["runs"][0]["jobs"][0]["log"]
    assert native["runs"][0]["jobs"][0]["checkout_provenance"] == "unproven:run_head_is_not_checkout_sha"
    assert "Requirement coverage" in native["authority_notice"]
    assert client.calls[0]["required_permissions"] == {"actions": "read"}


def test_wrong_native_head_is_rejected_without_downloading_log() -> None:
    api = NativeAPI(run_head="b" * 40)
    evidence = collect_ci_review_evidence(snapshot(), NativeClient(api))

    assert evidence.disposition == "partial"
    assert evidence.runs[0].disposition == "rejected:native_run_identity_mismatch"
    assert evidence.runs[0].jobs == ()


def test_collection_reports_log_truncation_and_stale_observation() -> None:
    current = snapshot()
    client = NativeClient(NativeAPI(run_head=current.subject.head_sha, log="x" * 20_000))
    collected = collect_ci_review_evidence(current, client)
    job = collected.runs[0].jobs[0]
    assert job.log_disposition == "truncated"
    assert job.omitted_log_chars == 12_000
    assert len(job.log) == 8_000

    status = GitHubActionsStatusResult(success=True, ids=[10], observation=current)
    stale = GitHubActionsStatusResult(success=True, ids=[11], observation=snapshot(attempt=3))
    rendered = json.loads(_collect_adversarial_ci_evidence(status, client, lambda: stale))
    assert rendered["native_job_execution"]["disposition"] == "superseded:observation_changed_during_collection"
    assert rendered["native_job_execution"]["runs"] == []


def test_unavailable_log_retains_native_job_catalog() -> None:
    current = snapshot()
    api = NativeAPI(run_head=current.subject.head_sha)

    def unavailable(**kwargs: object) -> str:
        raise RuntimeError("provider unavailable")

    api.actions.download_job_logs_for_workflow_run = unavailable
    evidence = collect_ci_review_evidence(current, NativeClient(api))

    assert evidence.runs[0].jobs[0].name == "environment tests"
    assert evidence.runs[0].jobs[0].log_disposition == "unavailable:RuntimeError"
    assert "named-test success" in json.loads(format_ci_review_evidence(evidence))["authority_notice"]


def test_invalidation_with_identical_facts_fences_old_logs() -> None:
    current = snapshot()
    status = GitHubActionsStatusResult(success=True, ids=[10], observation=current)
    refreshed = GitHubActionsStatusResult(success=True, ids=[10], observation=replace(current, invalidation_epoch=4))
    result = json.loads(_collect_adversarial_ci_evidence(status, NativeClient(NativeAPI(run_head=current.subject.head_sha)), lambda: refreshed))
    assert result["native_job_execution"]["disposition"] == "superseded:observation_changed_during_collection"
    assert result["native_job_execution"]["runs"] == []


def test_failed_downloads_consume_the_download_budget() -> None:
    current = snapshot()
    api = NativeAPI(run_head=current.subject.head_sha)
    original = api.__call__

    class ManyJobs(NativeAPI):
        def __call__(self, path: str, verb: str = "GET", query: object = None) -> dict[str, object]:
            result = original(path, verb, query)
            if path.endswith("/jobs"):
                job = result["jobs"][0]
                return {"jobs": [dict(job, id=i) for i in range(20)], "total_count": 20}
            return result

    provider = ManyJobs(run_head=current.subject.head_sha)
    attempts = []

    def unavailable(**kwargs: object) -> str:
        attempts.append(kwargs)
        raise RuntimeError("unavailable")

    provider.actions.download_job_logs_for_workflow_run = unavailable
    evidence = collect_ci_review_evidence(current, NativeClient(provider))
    assert len(attempts) == 12
    assert evidence.runs[0].jobs[12].log_disposition == "not_downloaded:budget"


def test_incomplete_or_rejected_catalog_is_not_reported_complete() -> None:
    current = snapshot()
    api = NativeAPI(run_head=current.subject.head_sha)
    original = api.__call__

    class PartialJobs(NativeAPI):
        def __call__(self, path: str, verb: str = "GET", query: object = None) -> dict[str, object]:
            result = original(path, verb, query)
            if path.endswith("/jobs"):
                result["total_count"] = 2
                result["jobs"][0]["run_id"] = 11
            return result

    evidence = collect_ci_review_evidence(current, NativeClient(PartialJobs(run_head=current.subject.head_sha)))
    assert evidence.disposition == "partial"
    assert evidence.runs[0].omitted_jobs == 2
    assert evidence.runs[0].jobs == ()
