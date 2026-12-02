"""Typed verification metadata survives ordinary/deferred persistence without new authority."""

from dataclasses import replace

import pytest

from auto_coder.adversarial_validator import AdversarialValidationResult, RequirementCoverageEntry
from auto_coder.ci_review_evidence import (
    CIJobReviewEvidence,
    CIJobReviewMetadata,
    CIReviewEvidence,
    CIReviewEvidenceMetadata,
    CIRunReviewEvidence,
    CIRunReviewMetadata,
    ci_review_evidence_metadata,
)
from auto_coder.deferred_pr_validation import DeferredPRValidation, DeferredPRValidationStore
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from auto_coder.validation_runners import DynamicCheckExecution, VerificationExecutionMetadata, verification_execution_metadata

HEAD = "a" * 40
BASE = "b" * 40
RAW_LOG = "raw-ci-log-must-not-be-durable"
RAW_OUTPUT = "raw-process-output-must-not-be-durable"


def _ci_metadata(name="native tests"):
    evidence = CIReviewEvidence(
        repository="owner/repo",
        pr_number=7,
        admitted_head_sha=HEAD,
        observation_cycle="observed-cycle",
        invalidation_epoch=3,
        disposition="partial",
        omitted_run_count=1,
        runs=(
            CIRunReviewEvidence(
                ".github/workflows/test.yml",
                "10",
                2,
                HEAD,
                "partial",
                jobs=(CIJobReviewEvidence(100, name, "completed", "success", "unavailable", log=RAW_LOG, diagnostic="job log retrieval failed"),),
                omitted_job_count=4,
            ),
            CIRunReviewEvidence(".github/workflows/other.yml", "20", None, HEAD, "unavailable", omitted_job_count=None, diagnostic="job catalog unavailable"),
        ),
    )
    return ci_review_evidence_metadata(evidence, phase="initial", observation_availability="known")


def _result(kind, verdict, *, profile_name="native-python"):
    refused = verdict == "INCONCLUSIVE"
    execution = DynamicCheckExecution(
        success=not refused,
        output=RAW_OUTPUT,
        errors="raw-process-stderr-must-not-be-durable",
        profile_name=profile_name,
        requested_target="tests/test_sample.py" if kind == "test" else None,
        command=("python", "-B", "temporary.py"),
        executed_sha=HEAD,
        final_sha=HEAD,
        started=not refused,
        completed=not refused,
        returncode=None if refused else 0,
        execution_outcome="not_started" if refused else "completed",
        execution_kind=kind,
        invocation_id="probe-invocation" if kind == "probe" else None,
        source_digest="c" * 64 if kind == "probe" else None,
        request_digest="d" * 64 if kind == "probe" else None,
        repository="owner/repo",
        pr_number=7,
        base_sha=BASE,
        validation_snapshot="requirements-snapshot",
        requirement_ids=("#1/REQ-001",),
        stdout_complete=None if refused else True,
        stderr_complete=None if refused else True,
    )
    status = {"ERROR": "failed", "EXHAUSTED": "deferred", "INCONCLUSIVE": "not_requested", "PASS": "completed"}[verdict]
    receipt = verification_execution_metadata(execution, phase="request" if refused else "adjudication", adjudication_status=status)
    return AdversarialValidationResult(
        result=verdict,
        summary="Retained semantic decision.",
        attempt_id="attempt-one",
        attempt_sequence=1,
        requirement_coverage=[RequirementCoverageEntry("#1/REQ-001", "VERIFIED" if verdict == "PASS" else "UNVERIFIED", "Existing semantic evidence.")],
        verification_execution=receipt,
        ci_review_evidence_history=(_ci_metadata(),),
        retry_not_before_epoch=1900000123.0 if verdict == "EXHAUSTED" else None,
    )


def _proposal(result):
    return DeferredPRValidation.from_result(
        repository="owner/repo",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        attempt_id=result.attempt_id,
        attempt_sequence=result.attempt_sequence,
        review_id="review-one",
        policy_identity="policy-one",
        thread_snapshot="threads-one",
        validation_snapshot="requirements-snapshot",
        context_identity="context-one",
        input_snapshot="input-one",
        result=result,
    )


def _assert_typed_metadata(restored, original):
    assert isinstance(restored.verification_execution, VerificationExecutionMetadata)
    assert restored.verification_execution == original.verification_execution
    assert isinstance(restored.ci_review_evidence_history, tuple)
    assert restored.ci_review_evidence_history == original.ci_review_evidence_history
    summary = restored.ci_review_evidence_history[0]
    assert isinstance(summary, CIReviewEvidenceMetadata) and isinstance(summary.runs, tuple)
    assert all(isinstance(run, CIRunReviewMetadata) for run in summary.runs)
    assert isinstance(summary.runs[0].jobs, tuple) and isinstance(summary.runs[0].jobs[0], CIJobReviewMetadata)
    assert summary.runs[0].omitted_job_count == 4
    assert summary.runs[1].omitted_job_count is None and summary.runs[1].run_attempt is None
    assert summary.observation_availability == "known" and summary.collection_disposition == "partial"
    assert restored.result == original.result and restored.is_pass == original.is_pass
    assert restored.allows_auto_merge == original.allows_auto_merge
    assert restored.retry_not_before_epoch == original.retry_not_before_epoch
    assert restored.accepted_finding_projection is None and restored.reviewer_session_registry is None


@pytest.mark.parametrize("kind", ["test", "probe"])
@pytest.mark.parametrize("verdict", ["ERROR", "EXHAUSTED", "INCONCLUSIVE", "PASS"])
def test_typed_receipt_and_ci_hierarchy_survive_ordinary_and_deferred_restart(tmp_path, kind, verdict):
    original = _result(kind, verdict)
    ordinary_path = tmp_path / "ordinary.json"
    ordinary_path.write_text(serialize_ordinary_result(original), encoding="utf-8")
    restored = deserialize_ordinary_result(ordinary_path.read_text(encoding="utf-8"))
    _assert_typed_metadata(restored, original)

    pending_path = tmp_path / "pending.json"
    store = DeferredPRValidationStore("owner/repo", pending_path)
    proposal = _proposal(original)
    store.retain(proposal)
    store.defer(proposal.attempt_id, "rate_limit_cooldown", 1900000200.0)
    retained = DeferredPRValidationStore("owner/repo", pending_path).load(7)
    assert retained is not None and retained.retry_not_before == 1900000200.0
    assert retained.result_payload == proposal.result_payload
    _assert_typed_metadata(retained.restore_result(), original)

    durable = ordinary_path.read_text() + pending_path.read_text()
    assert RAW_OUTPUT not in durable and RAW_LOG not in durable
    assert "raw-process-stderr-must-not-be-durable" not in durable
    without_diagnostics = replace(original, verification_execution=None, ci_review_evidence_history=())
    assert without_diagnostics.allows_auto_merge == original.allows_auto_merge


def test_metadata_projections_redact_before_bounds_and_durable_storage(tmp_path, monkeypatch):
    secret = "configured-metadata-secret-123456789"
    monkeypatch.setenv("METADATA_RETENTION_TEST_TOKEN", secret)
    original = _result("probe", "ERROR", profile_name="x" * 505 + secret)
    original.ci_review_evidence_history = (_ci_metadata("y" * 290 + secret),)
    assert original.verification_execution.metadata_truncated
    pending_path = tmp_path / "pending.json"
    DeferredPRValidationStore("owner/repo", pending_path).retain(_proposal(original))
    payload = serialize_ordinary_result(original) + pending_path.read_text()
    assert secret not in payload and secret[:10] not in payload
    assert RAW_OUTPUT not in payload and RAW_LOG not in payload
    restored = DeferredPRValidationStore("owner/repo", pending_path).load(7).restore_result()
    _assert_typed_metadata(restored, original)
    assert not restored.is_pass and not restored.allows_auto_merge
