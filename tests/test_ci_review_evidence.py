"""Native CI evidence reaches the real adversarial prompt without gate authority."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.adversarial_validator import AdversarialValidationContext, IssueRequirement, run_adversarial_validation
from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_review_evidence import CIReviewEvidenceLimits, collect_ci_review_evidence
from auto_coder.github_ci_observer import ci_read_phase, end_ci_read_phase
from auto_coder.local_ci_evidence import LOCAL_EVIDENCE_ENV
from auto_coder.reviewer_session_registry import ReviewerSessionRegistry
from auto_coder.util.github_action import _check_github_actions_status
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


def test_local_complete_file_reaches_actual_prompt_without_inline_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "evidence"
    root.mkdir(mode=0o700)
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(root))
    monkeypatch.setenv("LOCAL_EVIDENCE_TEST_TOKEN", "configured-private-credential")
    api = NativeCI()
    api.jobs[0]["name"] = "../../untrusted-filename"
    api.log = "unique-searchable-output\n" * 500 + "ghp_verySecretToken123\nconfigured-private-credential\n"
    result, prompt, _ = _review(api, tmp_path)
    job = _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]
    reference = job["local_file"]
    text = Path(reference["log"]).read_text()
    assert text == "unique-searchable-output\n" * 500 + "[REDACTED]\n[REDACTED]\n"
    assert reference["complete"] is True
    assert Path(reference["log"]).name == "run-10-attempt-1-job-100.log"
    assert reference["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert reference["bytes"] == len(text.encode())
    assert job["log"] == ""
    assert "unique-searchable-output" not in prompt
    assert "verySecretToken123" not in prompt
    assert "configured-private-credential" not in prompt
    assert "configured-private-credential" not in text
    assert "ghp_verySecretToken123" not in text
    manifest = json.loads(Path(reference["manifest"]).read_text())
    assert manifest["identity"]["run_id"] == "10"
    assert manifest["identity"]["attempt"] == 1
    assert manifest["identity"]["job_id"] == 100
    assert manifest["reference"] == reference
    assert manifest["checkout_provenance"].startswith("unknown")
    assert reference["source_url"] == "https://github.com/owner/repo/actions/runs/10/job/100"
    assert "checkout_observation" not in prompt
    assert Path(reference["log"]).stat().st_mode & 0o777 == 0o600
    assert Path(reference["manifest"]).stat().st_mode & 0o777 == 0o600
    assert Path(reference["log"]).parent.stat().st_mode & 0o777 == 0o700
    assert result.result == "INCONCLUSIVE"
    assert not result.is_pass


def test_local_oversized_source_is_explicitly_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(tmp_path))
    api = NativeCI()
    api.log = "begin\n" + "middle\n" * 100 + "end\n"
    with ci_read_phase("local-oversize"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_log_bytes=100))
    job = evidence.runs[0].jobs[0]
    assert job.disposition == "truncated"
    assert job.local_file is not None
    assert not job.local_file.complete
    assert job.local_file.scope == "source_head_and_tail"
    text = Path(job.local_file.log).read_text()
    assert text.startswith("begin\n") and text.endswith("end\n")
    assert "OUTPUT OMITTED" in text
    assert json.loads(Path(job.local_file.manifest).read_text())["checkout_provenance"].startswith("unknown")
    assert job.log == ""


@pytest.mark.parametrize("mode", ["unset", "empty", "local"])
def test_ordinary_opt_in_selects_bounded_file_profile_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    root = tmp_path / "evidence"
    root.mkdir(mode=0o700)
    monkeypatch.delenv(LOCAL_EVIDENCE_ENV, raising=False)
    if mode != "unset":
        monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(root) if mode == "local" else "")
    api = NativeCI()
    api.log = "source beginning\n" + "safe synthetic output\n" * 30000 + "source end\n"
    result, prompt, _ = _review(api, tmp_path)
    evidence = _payload(prompt)["job_execution_evidence"]
    job = evidence["runs"][0]["jobs"][0]
    if mode == "local":
        assert evidence["limits"]["max_log_bytes"] == 4 * 1024 * 1024
        assert evidence["limits"]["max_logs"] == 8
        assert job["disposition"] == "complete"
        assert job["local_file"]["complete"] is True
        assert Path(job["local_file"]["log"]).read_text() == api.log
        assert job["local_file"]["bytes"] == len(api.log.encode())
        assert job["log"] == ""
        assert "safe synthetic output" not in prompt
    else:
        assert evidence["limits"]["max_log_bytes"] == 262144
        assert job["disposition"] == "truncated"
        assert job["local_file"] is None
        assert len(job["log"]) <= 4000
        assert job["log"].startswith("source beginning\n")
        assert job["log"].endswith("source end\n")
        assert not list(root.iterdir())
    assert result.result == "INCONCLUSIVE" and not result.is_pass


def test_ordinary_local_profile_marks_over_four_mib_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(tmp_path))
    api = NativeCI()
    api.log = "begin\n" + "safe output\n" * 400000 + "end\n"
    with ci_read_phase("local-fixed-profile-oversized"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD)
    job = evidence.runs[0].jobs[0]
    assert evidence.disposition == "partial" and job.disposition == "truncated"
    assert job.local_file is not None and not job.local_file.complete
    assert job.local_file.bytes <= 4 * 1024 * 1024
    text = Path(job.local_file.log).read_text()
    assert text.startswith("begin\n") and text.endswith("end\n")
    assert "OUTPUT OMITTED" in text and job.log == ""


def test_ordinary_local_profile_has_eight_log_aggregate_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(tmp_path))
    api = NativeCI()
    api.jobs = [{**api.jobs[0], "id": 100 + index} for index in range(9)]
    with ci_read_phase("local-fixed-profile-aggregate"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD)
    jobs = evidence.runs[0].jobs
    references = [job.local_file for job in jobs if job.local_file is not None]
    assert evidence.limits.max_logs * evidence.limits.max_log_bytes == 32 * 1024 * 1024
    assert api.downloads == list(range(100, 108))
    assert len(references) == 8 and jobs[-1].disposition == "omitted"
    assert sum(reference.bytes for reference in references) <= 32 * 1024 * 1024
    assert all(reference.complete for reference in references)


@pytest.mark.parametrize("failure", ["unavailable", "superseded", "job_mismatch", "run_mismatch", "second_read_unavailable", "private_root_unavailable"])
def test_local_rejected_evidence_exposes_no_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    root = tmp_path / "evidence"
    root.mkdir(mode=0o700)
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(root))
    api = NativeCI()
    if failure == "unavailable":
        api.log_error = True
    elif failure == "superseded":
        api.on_download = lambda: end_ci_read_phase("invalidated")
    elif failure == "job_mismatch":
        api.jobs[0]["head_sha"] = "c" * 40
    elif failure == "run_mismatch":
        api.on_download = lambda: api.run.update(run_attempt=2)
    elif failure == "second_read_unavailable":

        def fail_second_read():
            if api.run_reads == 2:
                raise RuntimeError("read unavailable")

        api.on_run_read = fail_second_read
    else:
        root.chmod(0o755)
    _, prompt, _ = _review(api, tmp_path)
    evidence = _payload(prompt)["job_execution_evidence"]
    assert not list(root.iterdir())
    assert api.log not in prompt
    for run in evidence["runs"]:
        for job in run["jobs"]:
            assert job["local_file"] is None
            assert job["log"] == ""


def test_local_invalidation_during_write_removes_packet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_coder import ci_review_evidence as collector

    root = tmp_path / "evidence"
    root.mkdir(mode=0o700)
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(root))
    original = collector.write_reference

    def invalidate(*args, **kwargs):
        reference = original(*args, **kwargs)
        end_ci_read_phase("invalidated during local write")
        return reference

    monkeypatch.setattr(collector, "write_reference", invalidate)
    _, prompt, _ = _review(NativeCI(), tmp_path)
    assert _payload(prompt)["job_execution_evidence"]["disposition"] == "superseded"
    assert not list(root.iterdir())


def test_local_manifest_never_infers_checkout_from_log_claims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(tmp_path))
    api = NativeCI()
    api.log = f"HEAD is now at ccccccc Merge {HEAD} into {'b' * 40}\n[command]/usr/bin/git log -1 --format=%H\n{'c' * 40}\n"
    with ci_read_phase("no-inferred-checkout"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD)
    reference = evidence.runs[0].jobs[0].local_file
    assert reference is not None
    manifest = json.loads(Path(reference.manifest).read_text())
    assert manifest["checkout_provenance"].startswith("unknown")
    assert "checkout_observation" not in manifest
    assert evidence.runs[0].checkout_provenance.startswith("UNKNOWN")
    assert Path(reference.log).read_text() == api.log


def test_local_archive_member_limit_remains_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(tmp_path))
    api = NativeCI()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../../provider-name.log", "accepted-first-member\n")
        archive.writestr("tail.log", "omitted-last-member\n")
    api.log = buffer.getvalue()
    with ci_read_phase("local-archive"):
        status = _check_github_actions_status(REPOSITORY, PR, AutomationConfig(), api)
        evidence = collect_ci_review_evidence(api, status.observation, REPOSITORY, 7, HEAD, limits=CIReviewEvidenceLimits(max_archive_members=1))
    job = evidence.runs[0].jobs[0]
    assert job.disposition == "truncated"
    assert job.local_file is not None
    assert job.local_file.complete is False
    assert job.local_file.scope == "archive_prefix; source tail unavailable"
    assert Path(job.local_file.log).read_text() == "accepted-first-member\n"
    assert Path(job.local_file.log).name == "run-10-attempt-1-job-100.log"


@pytest.mark.parametrize("mode", ["retention", "symlink", "write_failure"])
def test_local_storage_failure_is_explicit_and_leaves_no_partial_packet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    from auto_coder import ci_review_evidence as collector

    root = tmp_path / "evidence"
    root.mkdir(mode=0o700)
    selected = root
    if mode == "retention":
        for index in range(16):
            (root / f"existing-{index}").mkdir(mode=0o700)
    elif mode == "symlink":
        selected = tmp_path / "link"
        selected.symlink_to(root, target_is_directory=True)
    else:
        original = collector.write_reference

        def failed_write(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("simulated write failure after file creation")

        monkeypatch.setattr(collector, "write_reference", failed_write)
    before = set(root.iterdir())
    monkeypatch.setenv(LOCAL_EVIDENCE_ENV, str(selected))
    _, prompt, _ = _review(NativeCI(), tmp_path)
    evidence = _payload(prompt)["job_execution_evidence"]
    assert evidence["disposition"] == "partial"
    job = evidence["runs"][0]["jobs"][0]
    assert job["disposition"] == "unavailable"
    assert job["local_file"] is None
    assert job["log"] == ""
    assert set(root.iterdir()) == before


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


def test_target_correction_recollects_new_observation_and_attempt(tmp_path: Path) -> None:
    api = NativeCI()
    requested = json.loads(RESPONSE)
    requested["dynamic_check_requested"] = "run environment tests"
    _, prompt, manager = _review(api, tmp_path, response=json.dumps(requested), correction=True)
    correction_prompt = manager.continue_session.call_args.args[1]
    initial = _payload(prompt)["job_execution_evidence"]
    corrected = _payload(correction_prompt, correction=True)["job_execution_evidence"]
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
