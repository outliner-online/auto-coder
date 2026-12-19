"""Controller receipt projections and published-summary applicability regressions."""

from dataclasses import replace

from auto_coder.adversarial_validator import AdversarialValidationResult, format_adversarial_review_summary
from auto_coder.ci_review_evidence import CIReviewEvidenceMetadata, CIRunReviewMetadata
from auto_coder.pr_processor import _parse_adversarial_validation_retry_not_before
from auto_coder.validation_runners import DynamicCheckExecution, RunnerPreparationMetadata, RunnerPreparationStage, VerificationExecutionMetadata, verification_execution_metadata
from auto_coder.verification_reporting import verification_audit_fields, verification_report_lines, verification_trace_facts


def test_unknown_and_not_started_observations_are_distinct_in_report_and_trace():
    unknown = AdversarialValidationResult(result="BLOCKED", verification_execution=VerificationExecutionMetadata(verification_phase="execution"))
    refused = replace(unknown, verification_execution=VerificationExecutionMetadata(started=False, completed=False, execution_outcome="not_started", verification_phase="request", adjudication_status="not_requested"))
    assert verification_trace_facts(unknown)["verification_started"] == "unknown"
    assert verification_trace_facts(refused)["verification_started"] is False
    assert "started=unknown" in "\n".join(verification_report_lines(unknown))
    assert "started=false" in "\n".join(verification_report_lines(refused))
    assert verification_audit_fields(unknown)["verification_execution"]["started"] is None


def test_unavailable_job_catalog_retains_run_diagnostic_and_unknown_omission():
    summary = CIReviewEvidenceMetadata(
        phase="initial",
        repository="owner/repo",
        pr_number=1,
        admitted_head_sha="a" * 40,
        observation_availability="known",
        collection_disposition="partial",
        runs=(CIRunReviewMetadata(".github/workflows/test.yml", "10", 2, "a" * 40, "unavailable", omitted_job_count=None, diagnostic="job catalog unavailable"),),
    )
    result = AdversarialValidationResult(result="INCONCLUSIVE", ci_review_evidence_history=(summary,))
    report = "\n".join(verification_report_lines(result))
    facts = verification_trace_facts(result)
    assert "collection=unavailable" in report and "omitted jobs=unknown" in report
    assert "job catalog unavailable" in report and facts["ci_run_diagnostics"]
    assert facts["ci_omitted_jobs_known_count"] == 0 and facts["ci_omitted_job_count_unknown"] is True
    budget = replace(summary, runs=(replace(summary.runs[0], disposition="partial", omitted_job_count=7, diagnostic="job budget exceeded"),))
    budget_facts = verification_trace_facts(replace(result, ci_review_evidence_history=(budget,)))
    assert budget_facts["ci_omitted_jobs_known_count"] == 7 and budget_facts["ci_omitted_job_count_unknown"] is False


def test_public_metadata_redacts_complete_secret_before_its_text_limit(monkeypatch):
    secret = "configured-private-value-123456789"
    monkeypatch.setenv("VERIFICATION_REPORT_TEST_TOKEN", secret)
    text = "x" * 505 + secret + " ghp_" + "A" * 36
    receipt = verification_execution_metadata(DynamicCheckExecution(profile_name=text, command=(text,) * 40), phase="execution")
    result = AdversarialValidationResult(result="ERROR", verification_execution=receipt)
    output = str(verification_audit_fields(result)) + str(verification_trace_facts(result)) + "\n".join(verification_report_lines(result))
    assert secret not in output and "configured-private" not in output and "ghp_" not in output
    assert receipt.metadata_truncated and receipt.command_omitted_count == 8
    assert "[REDACTED]" in output or "[truncated]" in output


def test_exhausted_published_summary_preserves_retry_applicability():
    result = AdversarialValidationResult(
        result="EXHAUSTED",
        summary="Reviewer capacity is exhausted",
        retry_not_before_epoch=1900000123.0,
        verification_execution=VerificationExecutionMetadata(started=True, completed=True, returncode=0, execution_outcome="completed", verification_phase="adjudication", adjudication_status="deferred"),
    )
    summary = format_adversarial_review_summary(result, "a" * 40)
    assert _parse_adversarial_validation_retry_not_before(summary) == 1900000123.0
    assert "EXHAUSTED" in summary and "adjudication=deferred" in summary
    assert "started=true; completed=true; exit=0" in summary


def test_preparation_failure_reports_its_process_without_inventing_a_test_process():
    preparation = RunnerPreparationMetadata(
        profile_name="native-local",
        profile_digest="1" * 64,
        configuration_digest="2" * 64,
        request_digest="3" * 64,
        requested_target="scripts/tests/nested/example.spec.ts",
        translated_target="nested/example.spec.ts",
        expected_sha="a" * 40,
        status="unavailable",
        stage="readiness",
        observations=(
            RunnerPreparationStage("prepare", ("npm", "ci"), True, True, 0, "completed", "a" * 40, "a" * 40, True),
            RunnerPreparationStage("readiness", ("local-runner", "--version"), True, True, 7, "completed", "a" * 40, "a" * 40, True),
        ),
        diagnostic="The configured readiness command exited with status 7",
    )
    receipt = verification_execution_metadata(DynamicCheckExecution(started=False, completed=False, execution_outcome="not_started", preparation=preparation), phase="preparation", adjudication_status="not_requested")
    result = AdversarialValidationResult(result="INCONCLUSIVE", verification_execution=receipt)

    report = "\n".join(verification_report_lines(result))
    facts = verification_trace_facts(result)

    assert "Preparation: status=unavailable; stage=readiness" in report
    assert "prepare process: started=true; completed=true; exit=0" in report
    assert "readiness process: started=true; completed=true; exit=7" in report
    assert "Process: started=false; completed=false; exit=unknown; outcome=not_started" in report
    assert facts["preparation_readiness_started"] is True and facts["preparation_readiness_exit_code"] == 7
    assert facts["preparation_readiness_fences_intact"] is True
    assert facts["verification_started"] is False and facts["verification_exit_code"] == "unknown"
    assert facts["preparation_configuration_digest"] == "2" * 64 and facts["preparation_request_digest"] == "3" * 64
    assert verification_audit_fields(result)["verification_execution"]["preparation"]["observations"][1]["returncode"] == 7
    assert not result.allows_auto_merge


def test_preparation_unknown_and_test_nonzero_remain_independent_in_projections():
    preparation = RunnerPreparationMetadata(status="unknown", stage="readiness", observations=(RunnerPreparationStage(stage="readiness", started=None, completed=None, outcome="unknown"),))
    receipt = VerificationExecutionMetadata(started=True, completed=True, returncode=1, execution_outcome="completed", verification_phase="preparation", preparation=preparation)
    result = AdversarialValidationResult(result="ERROR", verification_execution=receipt)

    report = "\n".join(verification_report_lines(result))
    facts = verification_trace_facts(result)

    assert "readiness process: started=unknown; completed=unknown; exit=unknown" in report
    assert "Process: started=true; completed=true; exit=1; outcome=completed" in report
    assert facts["preparation_readiness_started"] == "unknown" and facts["preparation_readiness_exit_code"] == "unknown"
    assert facts["verification_started"] is True and facts["verification_exit_code"] == 1
    assert facts["preparation_status"] == "unknown"
