"""Production-origin regressions for Issue #2433 (attempt-bound validation evidence).

Every scenario starts at the real PR-processing entry (``_handle_pr_merge``) and
runs the real native attempt allocation, context resolution, manifest builder,
prompt assembly, ``BackendManager`` interaction recording, response
normalization/parsing, deterministic coverage check and ``ReviewAuditStore``
persistence. Only true I/O boundaries are controlled: the GitHub client, the
worktree checkout and the reviewer backend's raw response text.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from typing import Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from auto_coder.effective_decision_application import EffectiveDecisionStore
from auto_coder.execution_trace import get_trace_collector
from auto_coder.github_app_reviewer import ReviewPublicationResult
from auto_coder.pr_processor import _handle_pr_merge
from auto_coder.review_audit import ReviewAuditStore, StorageHealth, ValidationEvidenceReadStatus
from auto_coder.review_capture import validation_evidence
from auto_coder.review_capture.pr_adversarial_audit import PrAdversarialReviewTarget, record_reused
from tests.probe_admission_support import answer as probe_answer  # noqa: F401
from tests.probe_admission_support import assessment, probe_runtime, supported_probe
from tests.probe_profile import delegation, observe_probe  # noqa: F401
from tests.test_pr_adversarial_review_audit import (  # noqa: F401  (audit_store is a fixture)
    NON_JSON_PAYLOAD,
    PASS_PAYLOAD,
    PR_NUMBER,
    REPO_NAME,
    MockReviewerClient,
    _apply_standard_merge_gates,
    _build_backend_manager,
    _build_config,
    _build_github_client,
    _build_pr_data,
    _build_pr_repo,
    _static_worktree,
    _wire_backend,
    audit_store,
)


@pytest.fixture(autouse=True)
def _real_commands(_use_real_commands):
    """These tests drive real git boundaries; never stub them."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _issue_body(count: int, prefix: str = "Requirement") -> str:
    lines = "\n".join(f"REQ-{index:03d}: {prefix} number {index} holds." for index in range(1, count + 1))
    return f"## Objective\nExercise attempt-bound evidence.\n\n## Requirements\n{lines}\n"


def _verified_payload(ids: List[str]) -> str:
    coverage = [{"requirement_id": requirement_id, "status": "VERIFIED", "evidence": "sample.py: verified."} for requirement_id in ids]
    return json.dumps({"result": "PASS", "summary": "All requirements verified.", "findings": [], "requirement_coverage": coverage, "specification_gaps": [], "test_oracle_gaps": [], "thread_dispositions": [], "dynamic_check_requested": None})


class RecordingReviewer(MockReviewerClient):
    """Reviewer double that also keeps the exact prompts it received."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.prompts: List[str] = []

    def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
        self.prompts.append(prompt)
        return super()._run_llm_cli(prompt, is_noedit=is_noedit)

    def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
        self.prompts.append(prompt)
        return super().continue_session(session_id, prompt, is_noedit=is_noedit)


class Scenario:
    """One real ``_handle_pr_merge`` run wired to scripted reviewer responses."""

    def __init__(self, tmp_path, monkeypatch, store: ReviewAuditStore, *, issue_body: str, responses: List[str], session_id: Optional[str] = None, reviewer: Optional[RecordingReviewer] = None):
        self.store = store
        self.repo, self.head_sha = _build_pr_repo(tmp_path)
        self.issue_body = issue_body
        self.client = _build_github_client(self.head_sha, issue_body=issue_body, repo=self.repo)
        self.pr_data = _build_pr_data(self.head_sha, repo=self.repo)
        self.config = _build_config()
        self.reviewer = reviewer or RecordingReviewer("reviewer", responses=responses, session_id=session_id)
        self.manager = _build_backend_manager(monkeypatch, {"reviewer": self.reviewer}, "reviewer")
        _apply_standard_merge_gates(monkeypatch, mergeable=True, merge_result=False)
        _wire_backend(monkeypatch, self.manager)
        monkeypatch.setattr("auto_coder.pr_processor.isolated_pr_head_worktree", lambda *a, **k: _static_worktree(self.repo))
        monkeypatch.setattr("auto_coder.pr_processor.publish_adversarial_review", lambda *a, **k: ReviewPublicationResult(True, "COMMENT", ""))

    def run(self):
        return _handle_pr_merge(self.client, REPO_NAME, self.pr_data, self.config, {})

    def evaluation(self):
        records = self.store.get_recent_history(REPO_NAME, limit=50).records
        assert len(records) == 1
        return records[0]

    def evidence(self):
        record = self.evaluation()
        found = self.store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=record.native_report["attempt_id"])
        assert found.status == ValidationEvidenceReadStatus.AVAILABLE, found.status
        assert found.producer is not None
        return record, found.producer.payload


def _by_id(items: List[dict], key: str, value: str) -> dict:
    return next(item for item in items if item[key] == value)


# ---------------------------------------------------------------------------
# AS-001: returned VERIFIED entries rejected as unknown IDs
# ---------------------------------------------------------------------------


def test_twelve_unknown_verified_entries_are_diagnosable_and_not_accepted(tmp_path, monkeypatch, audit_store):
    body = _issue_body(12)
    unknown = [f"#98/REQ-{index:03d}" for index in range(1, 13)]
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=body, responses=[_verified_payload(unknown)])

    scenario.run()

    record, payload = scenario.evidence()
    qualified = [f"#99/REQ-{index:03d}" for index in range(1, 13)]

    # The real checker still rejects the response; twelve VERIFIED entries are not twelve accepted requirements.
    assert record.native_verdict == "ERROR"
    assert record.native_report["diagnostic_category"] == "unknown_requirement_coverage_id"

    assert payload["completeness"] == "complete" and payload["unrecorded"] == []
    identity = payload["identity"]
    assert identity["attempt_id"] == record.native_report["attempt_id"]
    assert identity["attempt_sequence"] == record.native_report["attempt_sequence"] >= 1
    assert identity["review_id"] == record.review_id
    assert identity["repository"] == REPO_NAME and identity["pr_number"] == PR_NUMBER
    assert identity["head_sha"] == scenario.head_sha and identity["base_sha"] == scenario.pr_data["base"]["sha"]
    assert identity["process_run_id"] == get_trace_collector().process_run_id
    assert payload["build"]["process_run_id"] == identity["process_run_id"]
    assert payload["build"]["source_revision"]["available"] is False and payload["build"]["source_revision"]["reason"]
    assert "execution_id" in identity["unavailable"]  # no execution scope is bound in this production path

    consumed = payload["input"]
    assert consumed["pr_body"]["sha256"] == _sha(scenario.pr_data["body"]) and consumed["pr_body"]["byte_length"] == len(scenario.pr_data["body"].encode())
    assert consumed["resolved_issues"] == []
    source = consumed["adopted_specification"]
    assert source["repository"] == "owner/planning" and source["path"]["sha256"] == _sha("changes/99.md") and source["commit"]
    assert source["document"] == {"state": "present", "sha256": _sha(body), "byte_length": len(body.encode())}
    assert consumed["capture_time_is_not_freshness"] is True
    assert consumed["linked_issue_context"]["sha256"]

    supplied = _by_id(payload["manifests"], "role", "supplied")
    checked = _by_id(payload["manifests"], "role", "checked")
    assert [entry["id"] for entry in supplied["entries"]] == qualified == [entry["id"] for entry in checked["entries"]]
    assert supplied["count"] == 12 and supplied["mode"] == "explicit-contract"
    assert supplied["identity_sha256"] == checked["identity_sha256"]
    assert supplied["validation_snapshot"] == checked["validation_snapshot"] and len(supplied["validation_snapshot"]) == 64
    assert supplied["entries"][0]["text"]["sha256"] == _sha("REQ-001: Requirement number 1 holds.".split(": ", 1)[1])

    response = payload["responses"][0]
    assert response["stage"] == "initial" and response["response_id"] == "r1"
    assert response["prompt"]["sha256"] == _sha(scenario.reviewer.prompts[0]) and response["prompt"]["byte_length"] == len(scenario.reviewer.prompts[0].encode())
    assert response["manifest_transmitted"] is True and response["supplied_manifest_id"] == supplied["manifest_id"]
    assert response["response"]["sha256"] == _sha(_verified_payload(unknown)) and response["response_state"] == "nonempty"
    assert response["semantic_payload"] is None  # direct JSON: normalization changed nothing
    assert response["parse"]["state"] == "parsed" and response["parse"]["parsed_verdict"] == "PASS"
    assert [(entry["id"], entry["status"]) for entry in response["parse"]["returned_entries"]] == [(rid, "VERIFIED") for rid in unknown]
    interaction = response["interaction"]
    assert interaction["association"] == "verified_review_scoped_interaction_records"
    assert interaction["interaction_ids"] == [record.interactions[0].interaction_id]
    assert interaction["backend_alias"] == "reviewer" and interaction["requested_model"] == "reviewer-model" and interaction["reported_model"] is None

    first = payload["coverage_checks"][0]
    assert first["performed"] is True and first["response_id"] == "r1"
    assert first["expected_ids"] == qualified and first["returned_ids"] == unknown
    assert first["unknown_ids"] == unknown and first["missing_ids"] == qualified and first["duplicate_ids"] == []
    assert first["returned_count"] == 12 and first["counts_are_returned_evidence_not_acceptance"] is True
    assert first["verdict_before"] == "PASS" and first["verdict_after"] == "ERROR"
    assert first["diagnostic_category"] == "unknown_requirement_coverage_id"
    assert first["supplied_manifest_id"] == supplied["manifest_id"] and first["checked_manifest_id"] == checked["manifest_id"]
    # The later final interpretation does not recompute a hypothetical accepted result.
    assert payload["coverage_checks"][-1]["performed"] is False and payload["coverage_checks"][-1]["not_performed_reason"] == "result_already_error_with_diagnostic"

    final = payload["final"]
    assert final["kind"] == "semantic_response" and final["verdict"] == "ERROR" and final["source_response_id"] == "r1"
    assert final["diagnostic_category"] == "unknown_requirement_coverage_id"

    by_sequence = scenario.store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_sequence=identity["attempt_sequence"])
    assert by_sequence.producer is not None and by_sequence.producer.review_id == record.review_id


def test_qualified_pass_response_records_an_accepted_check(tmp_path, monkeypatch, audit_store):
    qualified = [f"#99/REQ-{index:03d}" for index in range(1, 4)]
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(3), responses=[_verified_payload(qualified)])

    scenario.run()

    record, payload = scenario.evidence()
    assert record.native_verdict == "PASS"
    check = payload["coverage_checks"][0]
    assert check["unknown_ids"] == [] and check["missing_ids"] == [] and check["verdict_after"] == "PASS"
    assert payload["final"]["verdict"] == "PASS" and payload["final"]["kind"] == "semantic_response"


# ---------------------------------------------------------------------------
# AS-002: overlapping attempts cannot mix evidence
# ---------------------------------------------------------------------------


class GatedReviewer(RecordingReviewer):
    """Reviewer double whose response is held until the test releases it."""

    def __init__(self, name: str, response: str):
        super().__init__(name, responses=[response])
        self.entered = threading.Event()
        self.release = threading.Event()

    def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
        self.prompts.append(prompt)
        self.entered.set()
        assert self.release.wait(timeout=60), "test never released the reviewer"
        return self._next()


def test_overlapping_attempts_keep_their_own_consumed_inputs(tmp_path, monkeypatch, audit_store):
    first_body, second_body = _issue_body(2, "First"), _issue_body(2, "Second")
    repo, head_sha = _build_pr_repo(tmp_path)
    client = _build_github_client(head_sha, issue_body=first_body, repo=repo)
    pr_data = _build_pr_data(head_sha, repo=repo)
    config = _build_config()
    first_reviewer = GatedReviewer("first", _verified_payload([f"#99/REQ-{i:03d}" for i in (1, 2)]))
    second_reviewer = GatedReviewer("second", _verified_payload(["REQ-001"]))
    managers = [_build_backend_manager(monkeypatch, {"first": first_reviewer}, "first"), _build_backend_manager(monkeypatch, {"second": second_reviewer}, "second")]
    handed_out: List[object] = []
    handout_lock = threading.Lock()

    def _next_manager(validation_kind=None):
        from auto_coder.cli_helpers import AdversarialValidationAvailability

        with handout_lock:
            manager = managers[len(handed_out)]
            handed_out.append(manager)
        return AdversarialValidationAvailability(backend_manager=manager)

    _apply_standard_merge_gates(monkeypatch, mergeable=True, merge_result=False)
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", _next_manager)
    monkeypatch.setattr("auto_coder.pr_processor.isolated_pr_head_worktree", lambda *a, **k: _static_worktree(repo))
    monkeypatch.setattr("auto_coder.pr_processor.publish_adversarial_review", lambda *a, **k: ReviewPublicationResult(True, "COMMENT", ""))

    errors: List[BaseException] = []

    def _run():
        try:
            _handle_pr_merge(client, REPO_NAME, pr_data, config, {})
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    first = threading.Thread(target=_run)
    first.start()
    assert first_reviewer.entered.wait(timeout=60)
    # The Issue changes after the first attempt consumed it, before the second starts.
    from tests import test_pr_adversarial_review_audit as audit

    audit._audit_specifications.adopt(REPO_NAME, PR_NUMBER, 99, second_body)
    second = threading.Thread(target=_run)
    second.start()
    assert second_reviewer.entered.wait(timeout=60)
    # Both attempts are now at the reviewer boundary: release in reverse order.
    second_reviewer.release.set()
    second.join(timeout=60)
    first_reviewer.release.set()
    first.join(timeout=60)
    assert not errors and not first.is_alive() and not second.is_alive()

    records = audit_store.get_recent_history(REPO_NAME, limit=10).records
    assert len(records) == 2
    payloads: Dict[str, dict] = {}
    for record in records:
        found = audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=record.native_report["attempt_id"])
        assert found.producer is not None and found.producer.review_id == record.review_id
        payloads[found.producer.payload["manifests"][0]["entries"][0]["text"]["sha256"]] = found.producer.payload
    first_payload = payloads[_sha("First number 1 holds.")]
    second_payload = payloads[_sha("Second number 1 holds.")]

    assert first_payload["identity"]["attempt_id"] != second_payload["identity"]["attempt_id"]
    assert first_payload["identity"]["attempt_sequence"] != second_payload["identity"]["attempt_sequence"]
    assert first_payload["identity"]["review_id"] != second_payload["identity"]["review_id"]
    assert first_payload["input"]["adopted_specification"]["document"]["sha256"] == _sha(first_body)
    assert second_payload["input"]["adopted_specification"]["document"]["sha256"] == _sha(second_body)
    assert first_payload["responses"][0]["prompt"]["sha256"] == _sha(first_reviewer.prompts[0])
    assert second_payload["responses"][0]["prompt"]["sha256"] == _sha(second_reviewer.prompts[0])
    assert first_payload["responses"][0]["response"]["sha256"] != second_payload["responses"][0]["response"]["sha256"]
    assert first_payload["final"]["verdict"] == "PASS" and second_payload["final"]["verdict"] == "ERROR"
    assert first_payload["manifests"][0]["identity_sha256"] != second_payload["manifests"][0]["identity_sha256"]
    assert first_payload["responses"][0]["interaction"]["backend_alias"] == "first"
    assert second_payload["responses"][0]["interaction"]["backend_alias"] == "second"


# ---------------------------------------------------------------------------
# AS-003: follow-ups, normalization and refusal keep their own response identity
# ---------------------------------------------------------------------------


def _codex_envelope(message: str) -> str:
    return "\n".join([json.dumps({"type": "thread.started", "thread_id": "t"}), json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": message}})])


def test_cli_envelope_normalization_keeps_raw_and_semantic_fingerprints(tmp_path, monkeypatch, audit_store):
    envelope = _codex_envelope(PASS_PAYLOAD)
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[envelope])

    scenario.run()

    record, payload = scenario.evidence()
    response = payload["responses"][0]
    assert record.native_verdict == "PASS"
    assert response["response"]["sha256"] == _sha(envelope)
    assert response["semantic_payload"]["sha256"] == _sha(PASS_PAYLOAD) != response["response"]["sha256"]
    assert [entry["id"] for entry in response["parse"]["returned_entries"]] == ["#99/REQ-001"]


def test_malformed_response_is_not_an_empty_successful_coverage_set(tmp_path, monkeypatch, audit_store):
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[NON_JSON_PAYLOAD])

    scenario.run()

    record, payload = scenario.evidence()
    response = payload["responses"][0]
    assert response["parse"]["state"] == "failed" and response["parse"]["failure_category"]
    assert response["parse"]["returned_entries_observed"] is False and response["parse"]["returned_entries"] == []
    assert response["response"]["sha256"] == _sha(NON_JSON_PAYLOAD)
    assert payload["coverage_checks"][0]["performed"] is False
    assert payload["final"]["verdict"] == record.native_verdict != "PASS"


def test_duplicate_returned_ids_are_retained_as_parsed(tmp_path, monkeypatch, audit_store):
    ids = ["#99/REQ-001", "#99/REQ-001"]
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[_verified_payload(ids)])

    scenario.run()

    _record, payload = scenario.evidence()
    response = payload["responses"][0]
    assert response["parse"]["state"] == "failed"
    assert [entry["id"] for entry in response["parse"]["returned_entries"]] == ids
    assert payload["final"]["kind"] == "semantic_response"


@pytest.mark.parametrize(
    "submitted_id,checked_id,unknown_ids,verdict",
    [
        ("REQ-001", "#99/REQ-001", [], "PASS"),
        ("#98/REQ-001", "#98/REQ-001", ["#98/REQ-001"], "ERROR"),
    ],
)
def test_dynamic_followup_gets_its_own_response_and_check(tmp_path, monkeypatch, audit_store, submitted_id, checked_id, unknown_ids, verdict):
    ids = ["#99/REQ-001"]
    followup = _verified_payload([submitted_id])
    reviewer = RecordingReviewer("reviewer", responses=[_initial_with_dynamic_check(), followup], session_id="session-S")
    scenario = _dynamic_followup_scenario(tmp_path, monkeypatch, audit_store, reviewer)

    scenario.run()

    record, payload = scenario.evidence()
    first, second = payload["responses"]
    assert (first["stage"], second["stage"]) == ("initial", "dynamic_check_followup")
    assert first["response"]["sha256"] != second["response"]["sha256"] and first["prompt"]["sha256"] != second["prompt"]["sha256"]
    assert second["manifest_transmitted"] is True and second["supplied_manifest_id"] == first["supplied_manifest_id"]
    assert first["interaction"]["interaction_ids"] == [record.interactions[0].interaction_id]
    assert second["interaction"]["interaction_ids"] == [record.interactions[1].interaction_id]
    # Capture the submitted spelling even when both checks resolve to the same owner.
    assert second["response"]["sha256"] == _sha(followup)
    assert second["parse"]["returned_entries"] == [{"id": submitted_id, "status": "VERIFIED"}]
    assert first["parse"]["parsed_verdict"] == "PASS" and second["parse"]["parsed_verdict"] == "PASS"
    performed = [check for check in payload["coverage_checks"] if check["performed"]]
    assert [check["response_id"] for check in performed][:2] == ["r1", "r2"]
    assert performed[0]["returned_ids"] == ids and performed[0]["unknown_ids"] == []
    assert performed[1]["expected_ids"] == ids and performed[1]["returned_ids"] == [checked_id]
    assert performed[1]["unknown_ids"] == unknown_ids
    assert performed[1]["verdict_after"] == verdict
    assert payload["final"]["source_response_id"] == "r2"
    assert payload["final"]["verdict"] == record.native_verdict == verdict


def test_target_correction_continuation_names_the_manifest_it_continues(tmp_path, monkeypatch, audit_store):
    ids = ["#99/REQ-001"]
    initial = json.loads(_verified_payload(ids))
    initial["dynamic_check_requested"] = "tests/test_missing_target.py::test_missing"
    corrected = json.loads(_verified_payload(ids))
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[json.dumps(initial), json.dumps(corrected)], session_id="session-S")

    scenario.run()

    _record, payload = scenario.evidence()
    initial_response, correction = payload["responses"][0], payload["responses"][1]
    assert correction["stage"] == "target_correction"
    assert correction["manifest_transmitted"] is False and correction["supplied_manifest_id"] is None
    assert correction["continues_manifest_id"] == initial_response["supplied_manifest_id"]
    assert correction["prompt"]["sha256"] == _sha(scenario.reviewer.prompts[1])


def test_local_refusal_before_invocation_has_no_response(tmp_path, monkeypatch, audit_store):
    duplicate = "## Objective\nExercise.\n\n## Requirements\nREQ-001: greet() returns hello.\nREQ-001: greet() must not raise.\n"
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=duplicate, responses=[])
    scenario.manager = MagicMock()
    scenario.manager.get_current_backend_identity.side_effect = AssertionError("no backend before the manifest gate")
    _wire_backend(monkeypatch, scenario.manager)

    actions = scenario.run()
    assert any("eligibility" in action and "REQ-001" in action for action in actions), actions
    assert audit_store.get_recent_history(REPO_NAME, limit=10).records == []
    scenario.manager.get_current_backend_identity.assert_not_called()


def test_backend_fallback_attributes_the_response_to_the_producing_backend(tmp_path, monkeypatch, audit_store):
    from auto_coder.exceptions import AutoCoderUsageLimitError

    repo, head_sha = _build_pr_repo(tmp_path)
    client = _build_github_client(head_sha, issue_body=_issue_body(1), repo=repo)
    pr_data = _build_pr_data(head_sha, repo=repo)
    reviewer_a = RecordingReviewer("reviewer-a", raise_once=AutoCoderUsageLimitError("quota exceeded"))
    reviewer_b = RecordingReviewer("reviewer-b", responses=[PASS_PAYLOAD])
    manager = _build_backend_manager(monkeypatch, {"reviewer-a": reviewer_a, "reviewer-b": reviewer_b}, "reviewer-a")
    _apply_standard_merge_gates(monkeypatch, mergeable=True, merge_result=False)
    _wire_backend(monkeypatch, manager)
    monkeypatch.setattr("auto_coder.pr_processor.isolated_pr_head_worktree", lambda *a, **k: _static_worktree(repo))
    monkeypatch.setattr("auto_coder.pr_processor.publish_adversarial_review", lambda *a, **k: ReviewPublicationResult(True, "COMMENT", ""))

    _handle_pr_merge(client, REPO_NAME, pr_data, _build_config(), {})

    record = audit_store.get_recent_history(REPO_NAME, limit=10).records[0]
    found = audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=record.native_report["attempt_id"])
    interaction = found.producer.payload["responses"][0]["interaction"]
    assert interaction["interaction_ids"] == [i.interaction_id for i in record.interactions] and len(interaction["interaction_ids"]) == 2
    assert interaction["backend_alias"] == "reviewer-b" and interaction["requested_model"] == "reviewer-b-model"
    assert interaction["reported_model"] is None


# ---------------------------------------------------------------------------
# AS-004: partial, historical and unavailable evidence stay distinguishable
# ---------------------------------------------------------------------------


def test_input_capture_is_partial_until_the_response_completes(tmp_path, monkeypatch, audit_store):
    repo, head_sha = _build_pr_repo(tmp_path)
    client = _build_github_client(head_sha, issue_body=_issue_body(1), repo=repo)
    pr_data = _build_pr_data(head_sha, repo=repo)
    reviewer = GatedReviewer("held", PASS_PAYLOAD)
    manager = _build_backend_manager(monkeypatch, {"held": reviewer}, "held")
    _apply_standard_merge_gates(monkeypatch, mergeable=True, merge_result=False)
    _wire_backend(monkeypatch, manager)
    monkeypatch.setattr("auto_coder.pr_processor.isolated_pr_head_worktree", lambda *a, **k: _static_worktree(repo))
    monkeypatch.setattr("auto_coder.pr_processor.publish_adversarial_review", lambda *a, **k: ReviewPublicationResult(True, "COMMENT", ""))
    worker = threading.Thread(target=lambda: _handle_pr_merge(client, REPO_NAME, pr_data, _build_config(), {}))
    worker.start()
    try:
        assert reviewer.entered.wait(timeout=60)
        # A fresh reader on the same audit root, as after a controller restart.
        fresh = ReviewAuditStore(audit_root=audit_store._audit_root)
        running = fresh.get_recent_history(REPO_NAME, limit=10).records[0]
        found = fresh.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_sequence=1)
        assert found.status == ValidationEvidenceReadStatus.AVAILABLE and found.producer is not None
        partial = found.producer.payload
        assert found.producer.review_id == running.review_id and found.producer.completeness == "partial"
        assert partial["completeness"] == "partial" and {"response", "final_result"} <= set(partial["unrecorded"])
        assert partial["input"]["adopted_specification"]["document"]["sha256"] == _sha(_issue_body(1))
        assert partial["responses"][0]["prompt"]["sha256"] == _sha(reviewer.prompts[0])
        assert partial["responses"][0]["response_state"] == "pending" and partial["responses"][0]["response"]["state"] == "unavailable"
        assert "final" not in partial
    finally:
        reviewer.release.set()
        worker.join(timeout=60)
    completed = ReviewAuditStore(audit_root=audit_store._audit_root).get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_sequence=1)
    assert completed.producer.completeness == "complete" and completed.producer.payload["final"]["verdict"] == "PASS"


def test_reuse_observation_references_but_never_replaces_the_producer(tmp_path, monkeypatch, audit_store):
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[PASS_PAYLOAD])
    scenario.run()
    record, producer_payload = scenario.evidence()
    attempt_id, sequence = record.native_report["attempt_id"], record.native_report["attempt_sequence"]
    target = PrAdversarialReviewTarget(REPO_NAME, PR_NUMBER, scenario.head_sha)

    reuse_review_id = record_reused(target, policy_identity="p", source_review_id=None, native_verdict="PASS", attempt_id=attempt_id, attempt_sequence=sequence)
    unrelated_review_id = record_reused(target, policy_identity="p", source_review_id=None, native_verdict="PASS", attempt_id="not-a-recorded-attempt", attempt_sequence=99)

    from auto_coder.review_audit import ReviewEffectRecord

    audit_store.record_effect(REPO_NAME, ReviewEffectRecord(review_id=record.review_id, effect_id="e1", observation_time="t", disposition="confirmed"))
    found = audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=attempt_id)
    assert found.producer.review_id == record.review_id and found.producer.payload == producer_payload
    assert [row.review_id for row in found.reuse_observations] == [reuse_review_id]
    reuse = found.reuse_observations[0].payload["reuse"]
    assert reuse == {"source_review_id": record.review_id, "source_known": True, "fresh_invocation": False}
    # The production publication effect and the added one stay attributed to the producing review row.
    assert {effect.review_id for effect in found.effects} == {record.review_id}
    assert "e1" in {effect.effect_id for effect in found.effects}
    unknown = audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id="not-a-recorded-attempt")
    assert unknown.producer is None and unknown.reuse_observations[0].review_id == unrelated_review_id
    assert unknown.reuse_observations[0].payload["reuse"]["source_known"] is False


def test_legacy_missing_unsupported_and_corrupt_reads_are_distinct(tmp_path, monkeypatch, audit_store):
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[PASS_PAYLOAD])
    scenario.run()
    record, _payload = scenario.evidence()
    attempt_id = record.native_report["attempt_id"]
    db_path = audit_store._get_db_path(REPO_NAME)

    assert audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id="other").status == ValidationEvidenceReadStatus.NOT_FOUND
    assert audit_store.get_validation_evidence("other/repo", "1", attempt_id="x").status == ValidationEvidenceReadStatus.UNINITIALIZED

    connection = sqlite3.connect(db_path)
    with connection:
        connection.execute("UPDATE validation_evidence SET payload = 'not json'")
    assert audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=attempt_id).status == ValidationEvidenceReadStatus.CORRUPT
    with connection:
        connection.execute("UPDATE validation_evidence SET payload = '{}', schema_version = 99")
    assert audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=attempt_id).status == ValidationEvidenceReadStatus.UNSUPPORTED_SCHEMA
    with connection:
        connection.execute("DELETE FROM validation_evidence")
    # A pre-feature evaluation retained this native attempt, but not its extension.
    assert audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=attempt_id).status == ValidationEvidenceReadStatus.PRE_FEATURE
    with connection:
        connection.execute("DROP TABLE validation_evidence")
    connection.close()
    assert audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=attempt_id).status == ValidationEvidenceReadStatus.PRE_FEATURE
    monkeypatch.setattr(audit_store, "_connect_readonly", lambda repository: (None, StorageHealth.UNAVAILABLE))
    assert audit_store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=attempt_id).status == ValidationEvidenceReadStatus.UNAVAILABLE


# ---------------------------------------------------------------------------
# AS-005: limits and redaction
# ---------------------------------------------------------------------------


def test_oversized_and_sensitive_inputs_are_bounded_redacted_and_not_archived(tmp_path, monkeypatch, audit_store):
    secret = "configured-secret-value-12345"
    monkeypatch.setenv("REVIEW_SERVICE_API_TOKEN", secret)
    token = "ghp_" + "a" * 36
    marker = "UNIQUE-ISSUE-BODY-MARKER"
    body = _issue_body(600, marker)
    unknown = ["/etc/passwd", "https://example.com/private/path", "C:\\Users\\victim\\file.txt", f"id-{token}", f"id-{secret}", "x" * 3000] + [f"UNKNOWN-{index:04d}" for index in range(700)]
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=body, responses=[_verified_payload(unknown)])

    scenario.run()

    record, payload = scenario.evidence()
    found_row = sqlite3.connect(audit_store._get_db_path(REPO_NAME)).execute("SELECT payload FROM validation_evidence").fetchone()[0]
    retained = found_row.encode("utf-8")

    assert len(retained) <= validation_evidence.MAX_RECORD_BYTES
    for forbidden in (secret, token, marker, "/etc/passwd", "example.com/private", "victim", scenario.reviewer.prompts[0][:200], PASS_PAYLOAD):
        assert forbidden.encode() not in retained
    manifests = {m["role"]: m for m in payload["manifests"]}
    assert manifests["supplied"]["count"] == 600 and len(manifests["supplied"]["entries"]) <= validation_evidence.MAX_ENTRIES
    limits = payload["limits"]
    sections = {omission["section"]: omission for omission in limits["omissions"]}
    supplied_entries = sections["manifests.supplied-1.entries"]
    assert supplied_entries["source_count"] == 600 and supplied_entries["omitted"] == 600 - supplied_entries["retained"]
    # The digest still describes the complete (pre-clipping) manifest.
    expected_identity = validation_evidence.manifest_identity([(f"#99/REQ-{i:03d}", f"{marker} number {i} holds.") for i in range(1, 601)])
    assert manifests["supplied"]["identity_sha256"] == expected_identity
    returned = payload["responses"][0]["parse"]
    assert returned["returned_entry_count"] == len(unknown)
    omitted_identities = [entry["id"] for entry in returned["returned_entries"] if isinstance(entry["id"], dict)]
    assert omitted_identities and all(item["omitted"] and item["sha256"] and item["byte_length"] >= 0 for item in omitted_identities)
    reasons = {item["reason"] for item in omitted_identities}
    assert {"path_or_url_like", "redacted", "too_long"} <= reasons
    assert returned["returned_entry_count"] > len(returned["returned_entries"])  # the retained list is capped, and says so
    assert sections["responses.r1.returned_entries"]["source_count"] == len(unknown)
    assert all("value" not in item for item in omitted_identities)  # an omitted identity never carries a value
    final = payload["final"]
    assert len(final["diagnostic_reason"]) <= validation_evidence.MAX_TEXT_CHARS
    assert record.native_verdict == "ERROR" and final["verdict"] == "ERROR"


def test_text_is_redacted_before_it_is_clipped(tmp_path):
    token = "ghp_" + "b" * 36
    recorder = validation_evidence.AttemptEvidenceRecorder(validation_evidence.AttemptIdentity(repository=REPO_NAME, pr_number=1, review_id="r", attempt_id="a", attempt_sequence=1), validation_evidence.observe_controller_artifact())
    # The token straddles the 2000-char clip boundary: clipping first would leak a prefix.
    reason = "x" * (validation_evidence.MAX_TEXT_CHARS - 10) + token + " tail"
    recorder.observe_final(validation_evidence.FinalObservation(kind="local_without_semantic_response", verdict="ERROR", diagnostic_reason=reason))
    rendered = json.dumps(recorder.render_bounded())
    assert "ghp_" not in rendered
    assert "final.diagnostic_reason" in recorder.render_bounded()["limits"]["clipped_fields"] or "[REDACTED]" in rendered


def test_identity_changed_by_redaction_is_omitted_not_rewritten():
    limits = validation_evidence._Limits(10, 2000, ["super-secret-credential"])
    assert limits.identity("REQ-001") == "REQ-001"
    assert limits.identity("#99/REQ-001") == "#99/REQ-001"
    omitted = limits.identity("REQ-super-secret-credential")
    assert omitted["omitted"] is True and omitted["reason"] == "redacted" and "value" not in omitted
    assert limits.identity("src/auto_coder/secret.py")["reason"] == "path_or_url_like"


# ---------------------------------------------------------------------------
# AS-006: instrumentation stays outside validation authority
# ---------------------------------------------------------------------------


def _scenario_outcome(tmp_path, monkeypatch, store, *, kind: str):
    issue = _issue_body(2)
    ids = [f"#99/REQ-{i:03d}" for i in (1, 2)]
    if kind == "pass":
        scenario = Scenario(tmp_path, monkeypatch, store, issue_body=issue, responses=[_verified_payload(ids)])
    elif kind == "unknown":
        scenario = Scenario(tmp_path, monkeypatch, store, issue_body=issue, responses=[_verified_payload(["REQ-001", "REQ-002"])])
    elif kind == "exception":
        scenario = Scenario(tmp_path, monkeypatch, store, issue_body=issue, responses=[], reviewer=RecordingReviewer("reviewer", raise_once=RuntimeError("boom")))
    else:
        scenario = Scenario(tmp_path, monkeypatch, store, issue_body="## Objective\nx\n\n## Requirements\nREQ-001: a.\nREQ-001: b.\n", responses=[])
        scenario.manager = MagicMock()
        scenario.manager.get_current_backend_identity.side_effect = AssertionError("no backend")
        _wire_backend(monkeypatch, scenario.manager)
    actions = scenario.run()
    evaluation = None if kind == "refusal" else scenario.evaluation()
    github_calls = [call[0] for call in scenario.client.method_calls]
    # Normalize presentation-only invocation IDs; retain all context fingerprints.
    normalized_actions = [action.replace(scenario.head_sha[:8], "<head>") for action in actions]
    prompts = [
        re.sub(
            r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
            "<uuid>",
            prompt.replace(scenario.head_sha, "<head>"),
        )
        for prompt in scenario.reviewer.prompts
    ]
    return scenario, (normalized_actions, prompts, list(scenario.reviewer.calls), evaluation.native_verdict if evaluation else None, evaluation.native_report["diagnostic_category"] if evaluation else None, evaluation.execution_mode if evaluation else None, github_calls)


@pytest.mark.parametrize("kind", ["pass", "unknown", "exception", "refusal"])
def test_recorder_health_never_changes_validation_behavior(tmp_path, monkeypatch, kind):
    # Commit IDs feed the controller's validation snapshot and correction context.
    # Recorder health must be compared with identical authoritative inputs.
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2000-01-01T00:00:00+0000")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00+0000")
    outcomes = {}
    heads = set()
    for mode in ("healthy", "write_failure", "unavailable", "size_limited"):
        with pytest.MonkeyPatch.context() as mp:
            # Each mode is an independent recorder-health experiment. A
            # pending semantic decision from the preceding mode would turn
            # the next run into a durable resumption test instead.
            from tests.fixtures.review_specification import ReviewSpecifications

            mp.setattr("tests.test_pr_adversarial_review_audit._audit_specifications", ReviewSpecifications(mp, tmp_path / mode))
            EffectiveDecisionStore(REPO_NAME).storage_path.unlink(missing_ok=True)
            store = ReviewAuditStore(audit_root=tmp_path / mode / "audit")
            mp.setattr("auto_coder.review_capture.recorder._global_audit_store", store)
            if mode == "write_failure":
                mp.setattr(store, "record_validation_evidence", MagicMock(side_effect=RuntimeError("disk full")))
            elif mode == "unavailable":
                mp.setattr(store, "record_validation_evidence", lambda *a, **k: False)
                mp.setattr(store, "get_validation_evidence", MagicMock(side_effect=AssertionError("diagnostic reads must not run during validation")))
            elif mode == "size_limited":
                mp.setattr(validation_evidence, "MAX_RECORD_BYTES", 3000)
            scenario, outcome = _scenario_outcome(tmp_path / mode, mp, store, kind=kind)
            outcomes[mode] = outcome
            heads.add(scenario.head_sha)
            if kind == "refusal":
                assert store.get_recent_history(REPO_NAME, limit=10).records == []
            elif mode in ("healthy", "size_limited"):
                record = scenario.evaluation()
                found = ReviewAuditStore(audit_root=store._audit_root).get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=record.native_report["attempt_id"])
                payload = found.producer.payload
                assert len(json.dumps(payload).encode()) <= (validation_evidence.MAX_RECORD_BYTES if mode == "healthy" else 8000)
                if mode == "size_limited" and kind in ("pass", "unknown"):
                    assert payload["limits"]["omissions"] or payload["limits"].get("incomplete_reason")
                assert payload["final"]["verdict"] == record.native_verdict
                if kind == "exception":
                    assert payload["final"]["kind"] == "exception"
    assert len(heads) == 1
    assert outcomes["write_failure"] == outcomes["healthy"] == outcomes["unavailable"] == outcomes["size_limited"]
    if kind == "pass":
        assert outcomes["healthy"][3] == "PASS" and outcomes["healthy"][2] == ["fresh"]
    if kind == "refusal":
        assert outcomes["healthy"][2] == []


# ---------------------------------------------------------------------------
# Review follow-ups: failed follow-up attribution, model verdict, exact interaction
# association and PR source metadata
# ---------------------------------------------------------------------------


def _dynamic_followup_scenario(tmp_path, monkeypatch, store, reviewer: RecordingReviewer) -> Scenario:
    from tests.test_pr_adversarial_review_audit import _add_dynamic_check_script

    repo, head_sha = _build_pr_repo(tmp_path)
    head_sha = _add_dynamic_check_script(repo, head_sha)
    scenario = Scenario(tmp_path / "unused", monkeypatch, store, issue_body=_issue_body(1), responses=[], reviewer=reviewer)
    scenario.repo, scenario.head_sha = repo, head_sha
    scenario.client = _build_github_client(head_sha, issue_body=_issue_body(1), repo=repo)
    scenario.pr_data = _build_pr_data(head_sha, repo=repo)
    scenario.config.TEST_SCRIPT_PATH = str(repo / "scripts" / "test.sh")
    monkeypatch.setattr("auto_coder.pr_processor.isolated_pr_head_worktree", lambda *a, **k: _static_worktree(repo))
    return scenario


def _initial_with_dynamic_check() -> str:
    initial = json.loads(_verified_payload(["#99/REQ-001"]))
    initial["dynamic_check_requested"] = "tests/test_sample.py::test_greet"
    return json.dumps(initial)


def test_failed_followup_does_not_borrow_the_initial_response(tmp_path, monkeypatch, audit_store):
    class FailingFollowup(RecordingReviewer):
        def continue_session(self, session_id, prompt, is_noedit=False):
            self.prompts.append(prompt)
            self.calls.append("continue")
            raise RuntimeError("follow-up transport failed")

    reviewer = FailingFollowup("reviewer", responses=[_initial_with_dynamic_check()], session_id="session-S")
    scenario = _dynamic_followup_scenario(tmp_path, monkeypatch, audit_store, reviewer)

    scenario.run()

    record, payload = scenario.evidence()
    first, second = payload["responses"]
    assert record.native_verdict == "BLOCKED"
    assert first["parse"]["state"] == "parsed" and first["response_state"] == "nonempty"  # r1 stays as historical evidence
    assert second["stage"] == "dynamic_check_followup" and second["response_state"] == "unavailable"
    assert second["response"]["state"] == "unavailable"
    final = payload["final"]
    assert final["verdict"] == "BLOCKED"
    assert final["kind"] == "local_without_semantic_response" and final["source_response_id"] is None
    assert payload["coverage_checks"][-1]["response_id"] is None  # the final interpretation is not attached to r1's coverage


def test_model_verdict_is_kept_apart_from_parser_finding_precedence(tmp_path, monkeypatch, audit_store):
    payload_json = json.loads(_verified_payload(["#99/REQ-001"]))
    payload_json["findings"] = [
        {
            "finding_identity": "greet-return-value",
            "correction_identity": "greet-return-value-fix",
            "violated_requirement": "greet() returns the string hello",
            "requirement_id": "#99/REQ-001",
            "evidence_classification": "DEMONSTRATED",
            "reachability": "greet() is called directly",
            "required_behavior": "greet() returns hello",
            "actual_behavior": "greet() returns another string",
            "evidence": "sample.py",
            "counterexample": "greet() returns hell0",
            "test_gap": "No assertion exists",
            "suggested_regression_scenario": "Assert greet() == 'hello'",
            "anchor_path": "sample.py",
        }
    ]
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[json.dumps(payload_json)])

    scenario.run()

    record, payload = scenario.evidence()
    parse = payload["responses"][0]["parse"]
    assert parse["parsed_verdict"] == "PASS"  # what the model said
    assert parse["post_parse_verdict"] == "NEEDS_FIX"  # after the controller's finding precedence
    assert payload["coverage_checks"][0]["verdict_after"] == "NEEDS_FIX" == payload["final"]["verdict"] == record.native_verdict


def test_interaction_association_is_never_guessed_from_unassigned_records(tmp_path, monkeypatch, audit_store):
    reviewer = RecordingReviewer("reviewer", responses=[_initial_with_dynamic_check(), _verified_payload(["#99/REQ-001"])], session_id="session-S")
    scenario = _dynamic_followup_scenario(tmp_path, monkeypatch, audit_store, reviewer)
    real_get = audit_store.get_evaluation
    real_record = audit_store.record_interaction
    reads = {"count": 0}
    seen_interactions: List[str] = []

    def flaky_get(repository, review_id):
        reads["count"] += 1
        if reads["count"] == 2:  # the initial response's post-invocation read
            raise RuntimeError("transient read failure")
        return real_get(repository, review_id)

    def flaky_record(repository, interaction, credentials=None):
        if interaction.interaction_id not in seen_interactions:
            seen_interactions.append(interaction.interaction_id)
        if interaction.interaction_id == (seen_interactions[1] if len(seen_interactions) > 1 else None):
            return False  # the follow-up interaction write is lost
        return real_record(repository, interaction, credentials)

    monkeypatch.setattr(audit_store, "get_evaluation", flaky_get)
    monkeypatch.setattr(audit_store, "record_interaction", flaky_record)

    scenario.run()

    monkeypatch.undo()
    found = ReviewAuditStore(audit_root=audit_store._audit_root).get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_sequence=1)
    first, second = found.producer.payload["responses"]
    assert first["interaction"]["association"] == "unavailable" and first["interaction"]["backend_alias"] is None
    assert second["interaction"]["association"] == "unavailable" and second["interaction"]["interaction_ids"] == []
    assert second["interaction"]["backend_alias"] is None and second["interaction"]["requested_model"] is None


def test_pr_source_updated_at_is_retained_or_explicitly_unknown(tmp_path, monkeypatch, audit_store):
    with_metadata = Scenario(tmp_path / "with", monkeypatch, audit_store, issue_body=_issue_body(1), responses=[PASS_PAYLOAD])
    with_metadata.pr_data["updated_at"] = "2026-01-02T03:04:05Z"
    with_metadata.run()
    _record, payload = with_metadata.evidence()
    assert payload["input"]["pr_source_updated_at"] == "2026-01-02T03:04:05Z"
    assert payload["input"]["pr_source_updated_at"] != payload["input"]["captured_at"]

    other_store = ReviewAuditStore(audit_root=tmp_path / "other-audit")
    monkeypatch.setattr("auto_coder.review_capture.recorder._global_audit_store", other_store)
    without = Scenario(tmp_path / "without", monkeypatch, other_store, issue_body=_issue_body(1), responses=[PASS_PAYLOAD])
    without.run()
    _record, payload = without.evidence()
    assert payload["input"]["pr_source_updated_at"] is None


# Verification receipts must survive the complete production-to-view path.


def _verification_scenario(tmp_path, monkeypatch, store, *, kind, final=None, failure=False, exit_code=0, source_change=False, target="tests/test_verification.py"):
    import sys
    from pathlib import Path

    from auto_coder.adversarial_validator import format_adversarial_review_summary
    from auto_coder.validation_runners import ValidationRunnerProfile
    from auto_coder.verification_probes import VerificationProbeConfiguration
    from tests.test_pr_adversarial_review_audit import _git

    class FailingAdjudicator(RecordingReviewer):
        def continue_session(self, session_id, prompt, is_noedit=False):
            self.prompts.append(prompt)
            self.calls.append("continue")
            raise RuntimeError("controlled post-execution adjudication failure")

    initial = json.loads(_verified_payload(["#99/REQ-001"]))
    source = "from sample import greet\nassert greet() == " + repr("wrong" if exit_code else "hello") + "\nprint('temporary-program-output-marker')\n"
    if kind == "probe":
        initial["verification_probe"] = {"runtime": "python", "purpose": "Check the admitted greet implementation", "requirement_ids": ["#99/REQ-001"], "source": source, "target_code": "sample.greet", "intended_behavior": "Greet user", "expected_observation": "Returns hello"}
    else:
        initial["dynamic_check_requested"] = target
    reviewer_type = FailingAdjudicator if failure else RecordingReviewer
    reviewer = reviewer_type("reviewer", responses=[json.dumps(initial), final or _verified_payload(["#99/REQ-001"])], session_id="verification-session")
    scenario = Scenario(tmp_path, monkeypatch, store, issue_body=_issue_body(1), responses=[], reviewer=reviewer)
    scenario.config.VERIFICATION_PROBE_CONFIGURATION = VerificationProbeConfiguration(timeout_seconds=5)
    scenario.config.VERIFICATION_PROBE_CONFIGURATION_ERROR = None
    scenario.config.VALIDATION_RUNNER_PROFILES = (ValidationRunnerProfile("python-contract", (sys.executable, "-B"), "tests", (".py",), ".", "none", "none", 10, (), False),)
    scenario.config.VALIDATION_RUNNER_CONFIGURATION_ERROR = None
    (scenario.repo / "tests").mkdir()
    script = "from pathlib import Path\nimport sys\nsys.path.insert(0, str(Path.cwd()))\nPath('.agent-tmp').mkdir(exist_ok=True)\nwith Path('.agent-tmp/native-invocations').open('a') as log: log.write('run\\n')\n" + source
    if source_change:
        script += "Path('sample.py').write_text('def greet(): return 999\\n')\n"
    (scenario.repo / "tests/test_verification.py").write_text(script)
    _git(["add", "tests"], scenario.repo)
    _git(["commit", "--amend", "--no-edit", "-q"], scenario.repo)
    scenario.head_sha = _git(["rev-parse", "HEAD"], scenario.repo)
    scenario.client = _build_github_client(scenario.head_sha, issue_body=_issue_body(1), repo=scenario.repo)
    scenario.pr_data = _build_pr_data(scenario.head_sha, repo=scenario.repo)
    reports = []
    published = []

    def publish(repository, number, head, result, **kwargs):
        published.append(result)
        reports.append(format_adversarial_review_summary(result, head))
        return ReviewPublicationResult(True, "COMMENT", "")

    monkeypatch.setattr("auto_coder.pr_processor.publish_adversarial_review", publish)
    scenario.publication_reports = reports
    scenario.published_results = published
    return scenario


def _verification_trace(scenario, fact_key="verification_started"):
    from auto_coder.dashboard_detail import evidence_rows

    collector = get_trace_collector()
    with collector.start_execution(REPO_NAME, "pr", PR_NUMBER, origin="worker") as execution:
        actions = scenario.run()
    snapshot = collector.get_snapshot(repository=REPO_NAME, item_type="pr", item_number=PR_NUMBER)
    events = [event for event in snapshot.events if event.execution_id == execution.scope.execution_id and event.stage_id == "pr.adversarial-validation" and event.facts and fact_key in event.facts]
    return actions, events, evidence_rows(events)


def _probe_status(receipt):
    """Expose only known states on failure, never arbitrary receipt values."""
    probe = receipt.get("probe")
    probe = probe if isinstance(probe, dict) else {}
    stages = "protocol configuration qualification inputs_unavailable binding_mismatch classification cancelled runtime_unavailable network_unavailable ownership_unavailable limits_unavailable start_unknown not_started execution resource_limit source_after"

    def status(value, allowed):
        if value is None:
            return "absent"
        return value if type(value) is str and value in allowed.split() else "other"

    def flag(value):
        return value if type(value) is bool else None

    fields = {
        "probe_present": isinstance(receipt.get("probe"), dict),
        "verification_phase": status(receipt.get("verification_phase"), "request admission execution evidence_verification adjudication"),
        "execution_outcome": status(receipt.get("execution_outcome"), "not_started unknown completed timed_out interrupted"),
        "error_stage": status(receipt.get("error_stage"), stages),
        "adjudication_status": status(receipt.get("adjudication_status"), "not_requested pending deferred completed failed"),
        "classification": status(probe.get("classification"), "ALLOW DENY UNCERTAIN ERROR"),
        "classification_reason": status(probe.get("classification_reason"), "permit policy insufficient uncertain refusal transport protocol configuration"),
        "non_execution_reason": status(probe.get("non_execution_reason"), stages),
        **{key: flag(receipt.get(key)) for key in ("started", "completed")},
        **{key: flag(probe.get(key)) for key in ("preparation_started", "release_attempted", "generated_started", "settled")},
    }
    # Pytest abbreviates dictionary assertion messages, hiding later fields.
    return " ".join(f"{key}={value}" for key, value in fields.items())


@pytest.mark.parametrize("failure", ["transport", "malformed"])
def test_ownership_refusal_precedes_failed_adjudication(tmp_path, monkeypatch, audit_store, assessment, failure):
    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="probe", failure=failure == "transport", final="not valid JSON" if failure == "malformed" else None)
    scenario.config.VERIFICATION_PROBE_CONFIGURATION = assessment.settings
    diagnostics = observe_probe(monkeypatch)
    _actions, _events, rows = _verification_trace(scenario)
    record, payload = scenario.evidence()
    receipt = record.native_report["verification_execution"]
    assert receipt["started"] is False and receipt["completed"] is False and receipt["returncode"] is None
    assert receipt["error_stage"] == "ownership_unavailable" and receipt["execution_outcome"] == "not_started"
    candidate = receipt["probe"]
    assert candidate["classification"] == "ALLOW" and candidate["preparation_started"] is True
    assert candidate["release_attempted"] is False and candidate["generated_started"] is False
    assert payload["verification_execution"]["started"] is False
    assert any("probe_non_execution_reason: ownership_unavailable" in row["facts"] and "probe_release_attempted: false" in row["facts"] for row in rows)
    assert len(diagnostics) == 1
    assert re.fullmatch(r"site=auto_coder\.probe_process_owner:\d+ cause=OwnershipUnavailable errno=absent", diagnostics[0])


@pytest.mark.parametrize("kind,high_pipes", [("test", False), ("probe", False), ("probe", True)], ids=["test", "probe", "high-fd-probe"])
@pytest.mark.parametrize("failure", ["transport", "malformed"])
def test_completed_verification_failed_adjudication_reaches_audit_report_and_dashboard(tmp_path, monkeypatch, audit_store, kind, high_pipes, failure, request):
    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind=kind, failure=failure == "transport", final="not valid JSON" if failure == "malformed" else None)
    if kind == "probe":
        scenario.config.VERIFICATION_PROBE_CONFIGURATION = request.getfixturevalue("supported_probe").settings
        probe_diagnostics = observe_probe(monkeypatch, high_pipes=high_pipes)
    actions, events, rows = _verification_trace(scenario)
    record, payload = scenario.evidence()
    receipt = record.native_report["verification_execution"]
    assert record.native_verdict in {"ERROR", "BLOCKED"}
    assert receipt["started"] is True and receipt["completed"] is True and receipt["returncode"] == 0, f"{_probe_status(receipt)} {' '.join(probe_diagnostics)}" if kind == "probe" else ""
    if high_pipes:
        assert probe_diagnostics == ["high_stdout=True high_stderr=True high_status=True"]
        candidate = receipt["probe"]
        assert candidate["classification"] == "ALLOW" and candidate["preparation_started"] is True
        assert candidate["release_attempted"] is True and candidate["generated_started"] is True and candidate["settled"] is True
    assert receipt["execution_outcome"] == "completed"
    assert receipt["verification_phase"] == "adjudication" and receipt["adjudication_status"] == "failed"
    assert payload["verification_execution"]["completed"] is True and payload["verification_execution"]["returncode"] == 0
    assert record.native_report["findings"] == [] and record.native_report["test_oracle_gaps"] == []
    assert scenario.reviewer.calls == ["fresh", "continue"]
    if kind == "test":
        assert (scenario.repo / ".agent-tmp/native-invocations").read_text().splitlines() == ["run"]
    assert scenario.publication_reports and "started=true; completed=true; exit=0" in scenario.publication_reports[-1]
    assert "adjudication=failed" in scenario.publication_reports[-1]
    assert events and all(event.outcome in {"failed", "blocked"} for event in events)
    assert any("verification_completed: true" in row["facts"] and "verification_adjudication_status: failed" in row["facts"] for row in rows)
    assert "temporary-program-output-marker" not in json.dumps(record.native_report)
    assert "temporary-program-output-marker" not in json.dumps(payload)


@pytest.mark.parametrize("kind", ["test", "probe"])
def test_nonzero_verification_keeps_semantic_decision_separate_in_production_views(tmp_path, monkeypatch, audit_store, kind, request):
    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind=kind, exit_code=1)
    if kind == "probe":
        scenario.config.VERIFICATION_PROBE_CONFIGURATION = request.getfixturevalue("supported_probe").settings
    _actions, events, rows = _verification_trace(scenario)
    record, payload = scenario.evidence()
    receipt = record.native_report["verification_execution"]
    assert record.native_verdict == "PASS" and record.native_report["findings"] == [], _probe_status(receipt) if kind == "probe" else ""
    if kind == "probe":
        assert receipt["probe"]["classification"] == "ALLOW"
        assert receipt["probe"]["release_attempted"] is True and receipt["probe"]["settled"] is True
        assert receipt["probe"]["adjudication_status"] == "completed"
        assert any("probe_settled: true" in row["facts"] and "probe_classification: ALLOW" in row["facts"] and "probe_limit_denied: false" in row["facts"] for row in rows)
    assert receipt["started"] is True and receipt["completed"] is True and receipt["returncode"] == 1
    assert receipt["execution_outcome"] == "completed" and receipt["adjudication_status"] == "completed"
    assert "AssertionError" in scenario.reviewer.prompts[1]
    assert "exit=1" in scenario.publication_reports[-1]
    assert any("verification_exit_code: 1" in row["facts"] for row in rows)
    assert scenario.reviewer.calls == ["fresh", "continue"]


@pytest.mark.parametrize("readiness_exit", [0, 7])
def test_native_preparation_evidence_reaches_audit_report_and_dashboard_separately(tmp_path, monkeypatch, audit_store, readiness_exit):
    import sys
    from dataclasses import replace

    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="test", exit_code=1, final="not valid JSON")
    prepare = "from pathlib import Path; Path('.agent-tmp').mkdir(exist_ok=True); Path('.agent-tmp/prepared').write_text('prepared')"
    readiness = "from pathlib import Path; import sys; assert Path('.agent-tmp/prepared').read_text() == 'prepared'; print('private-' + 'readiness-output'); sys.exit(" + str(readiness_exit) + ")"
    scenario.config.VALIDATION_RUNNER_PROFILES = (replace(scenario.config.VALIDATION_RUNNER_PROFILES[0], prepare_argv=(sys.executable, "-B", "-c", prepare), readiness_argv=(sys.executable, "-B", "-c", readiness)),)

    _actions, events, rows = _verification_trace(scenario, "preparation_status")

    record, payload = scenario.evidence()
    receipt = record.native_report["verification_execution"]
    preparation = receipt["preparation"]
    assert record.native_verdict != "PASS"
    assert preparation["profile_name"] == "python-contract" and preparation["expected_sha"] == scenario.head_sha
    assert preparation["requested_target"] == preparation["translated_target"] == "tests/test_verification.py"
    assert len(preparation["profile_digest"]) == len(preparation["configuration_digest"]) == len(preparation["request_digest"]) == 64
    assert [(stage["stage"], stage["started"], stage["completed"], stage["returncode"], stage["outcome"], stage["fences_intact"]) for stage in preparation["observations"] if stage["command"]] == [
        ("prepare", True, True, 0, "completed", True),
        ("readiness", True, True, readiness_exit, "completed", True),
    ]
    expected_checks = ["prerequisites"] if readiness_exit else ["prerequisites", "runner"]
    assert [(stage["stage"], stage["started"], stage["completed"], stage["returncode"], stage["fences_intact"]) for stage in preparation["observations"] if not stage["command"]] == [(stage, False, False, None, True) for stage in expected_checks]
    saved = payload["verification_execution"]["preparation"]
    for field in ("profile_digest", "configuration_digest", "request_digest", "source_digest", "status", "stage", "expected_sha", "requested_target", "translated_target"):
        assert saved[field] == preparation[field]
    assert [(stage["stage"], stage["started"], stage["completed"], stage["returncode"], stage["outcome"], stage["fences_intact"]) for stage in saved["observations"]] == [
        (stage["stage"], stage["started"], stage["completed"], stage["returncode"], stage["outcome"], stage["fences_intact"]) for stage in preparation["observations"]
    ]
    assert record.native_report["findings"] == [] and record.native_report["test_oracle_gaps"] == []
    assert scenario.publication_reports and "Native test environment preparation" in scenario.publication_reports[-1]
    assert "readiness process: started=true; completed=true; exit=" + str(readiness_exit) in scenario.publication_reports[-1]
    assert events and any("preparation_readiness_exit_code: " + str(readiness_exit) in row["facts"] for row in rows)
    assert "private-readiness-output" not in json.dumps(record.native_report) + json.dumps(payload)

    if readiness_exit:
        assert preparation["status"] == "unavailable" and preparation["stage"] == "readiness"
        assert receipt["started"] is False and receipt["completed"] is False and receipt["returncode"] is None
        assert receipt["execution_outcome"] == "not_started" and receipt["verification_phase"] == "preparation"
        assert record.native_report["diagnostic_category"] == "dynamic_check_preparation_unavailable"
        assert not (scenario.repo / ".agent-tmp/native-invocations").exists()
        assert scenario.reviewer.calls == ["fresh"]
        assert any("verification_started: false" in row["facts"] and "preparation_status: unavailable" in row["facts"] for row in rows)
    else:
        assert preparation["status"] == "ready"
        assert receipt["started"] is True and receipt["completed"] is True and receipt["returncode"] == 1
        assert receipt["execution_outcome"] == "completed" and receipt["adjudication_status"] == "failed"
        assert (scenario.repo / ".agent-tmp/native-invocations").read_text().splitlines() == ["run"]
        assert scenario.reviewer.calls == ["fresh", "continue"]
        assert any("verification_exit_code: 1" in row["facts"] and "preparation_status: ready" in row["facts"] for row in rows)


def test_refused_native_target_is_visible_without_invented_execution_or_defect(tmp_path, monkeypatch, audit_store):
    invalid = json.loads(_verified_payload(["#99/REQ-001"]))
    invalid["dynamic_check_requested"] = "scripts/unconfigured.spec.ts"
    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="test", target=invalid["dynamic_check_requested"], final=json.dumps(invalid))
    _actions, events, rows = _verification_trace(scenario)
    record, _payload = scenario.evidence()
    receipt = record.native_report["verification_execution"]
    assert record.native_verdict in {"ERROR", "BLOCKED", "INCONCLUSIVE"}
    assert receipt["started"] is False and receipt["completed"] is False
    assert receipt["execution_outcome"] == "not_started" and receipt["returncode"] is None
    assert record.native_report["findings"] == [] and record.native_report["test_oracle_gaps"] == []
    assert not (scenario.repo / ".agent-tmp/native-invocations").exists()
    assert any("verification_started: false" in row["facts"] for row in rows)


def test_actual_source_rejection_keeps_completed_receipt_in_processor_and_view(tmp_path, monkeypatch, audit_store):
    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="test", source_change=True)
    _actions, events, rows = _verification_trace(scenario)
    record = scenario.evaluation()
    receipt = record.native_report["verification_execution"]
    assert record.native_verdict == "INCONCLUSIVE"
    assert receipt["started"] is True and receipt["completed"] is True and receipt["returncode"] == 0
    assert receipt["verification_phase"] == "evidence_verification"
    assert scenario.reviewer.calls == ["fresh"]
    assert len(scenario.published_results) == 1
    published = scenario.published_results[0]
    assert published.result == "INCONCLUSIVE" and not published.allows_auto_merge
    assert published.diagnostic_category == "review_workspace_changed"
    assert "changed during verification" in published.summary
    assert not published.findings and not published.open_test_oracle_gaps
    assert published.verification_execution.error_stage == receipt["error_stage"] == "source_after"
    assert any(event.outcome == "blocked" and event.facts["diagnostic_category"] == published.diagnostic_category for event in events)
    assert any("verification_completed: true" in row["facts"] and "verification_phase: evidence_verification" in row["facts"] for row in rows)


def test_post_return_head_fence_retains_result_receipt_without_exception_attachment(tmp_path, monkeypatch, audit_store):
    from auto_coder.editable_review import assert_review_workspace_unchanged
    from tests.test_pr_adversarial_review_audit import _git

    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="test")

    def reject_returned_workspace():
        _git(["checkout", "--detach", "HEAD^"], scenario.repo)
        assert_review_workspace_unchanged()

    monkeypatch.setattr("auto_coder.pr_processor.assert_review_workspace_unchanged", reject_returned_workspace)
    _actions, events, rows = _verification_trace(scenario)
    record, payload = scenario.evidence()
    receipt = record.native_report["verification_execution"]
    assert record.native_verdict == "ERROR"
    assert record.native_report["diagnostic_category"] == "verification_evidence_rejected"
    assert receipt["started"] is True and receipt["completed"] is True and receipt["returncode"] == 0
    assert receipt["execution_outcome"] == "completed" and receipt["verification_phase"] == "evidence_verification"
    assert receipt["adjudication_status"] == "completed"
    assert payload["verification_execution"]["returncode"] == 0
    assert any(row["outcome"] == "failed" and "verification_completed: true" in row["facts"] for row in rows)


@pytest.mark.parametrize("source_rejection", [False, True])
def test_unavailable_native_ci_logs_reach_metadata_report_and_real_trace_rows(tmp_path, monkeypatch, audit_store, source_rejection):
    from auto_coder.adversarial_validator import format_adversarial_review_summary
    from auto_coder.github_ci_observer import ci_read_phase
    from auto_coder.util.github_action import _check_github_actions_status
    from tests.test_ci_review_evidence import NativeCI

    response = json.loads(_verified_payload(["#99/REQ-001"]))
    response["result"] = "INCONCLUSIVE"
    response["requirement_coverage"][0] = {"requirement_id": "#99/REQ-001", "status": "UNVERIFIED", "evidence": "The current CI job log cannot be retrieved."}
    response["decision_critical_evidence_gaps"] = [{"requirement_id": "#99/REQ-001", "evidence_needed": "Inspect the current environment verification output", "recovery_attempts": ["Requested the exact current job log; the provider reported it unavailable."]}]
    if source_rejection:
        scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="test", source_change=True)
    else:
        scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[json.dumps(response)], session_id="ci-log-session")
    api = NativeCI()
    api.run["head_sha"] = scenario.head_sha
    api.run["pull_requests"] = [{"number": PR_NUMBER, "head": {"sha": scenario.head_sha}}]
    api.jobs[0]["head_sha"] = scenario.head_sha
    api.log_error = True
    scenario.client.api_for.side_effect = lambda *args, **kwargs: api
    scenario.client.authority_key_for.return_value = "controlled-native-credential"
    monkeypatch.setattr("auto_coder.pr_processor._check_github_actions_status", lambda *args, **kwargs: _check_github_actions_status(REPO_NAME, scenario.pr_data, scenario.config, api))
    reports = []

    def publish(repository, number, head, result, **kwargs):
        reports.append(format_adversarial_review_summary(result, head))
        return ReviewPublicationResult(True, "COMMENT", "")

    monkeypatch.setattr("auto_coder.pr_processor.publish_adversarial_review", publish)
    with ci_read_phase("verification-report-log-gap"):
        _actions, events, rows = _verification_trace(scenario, "ci_collection_disposition")
    record, payload = scenario.evidence()
    history = record.native_report["ci_review_evidence_history"]
    assert record.native_verdict == "INCONCLUSIVE" and record.native_report["findings"] == []
    assert record.native_report["test_oracle_gaps"] == []
    assert history and history[0]["observation_availability"] == "known"
    assert history[0]["runs"][0]["jobs"][0]["disposition"] == "unavailable"
    assert api.downloads == [(10, 1)]
    assert payload["ci_review_evidence_history"][0]["runs"][0]["jobs"][0]["disposition"] == "unavailable"
    assert any("ci_job_log_dispositions: unavailable=1" in row["facts"] for row in rows)
    assert len(reports) == 1
    assert "job log dispositions: unavailable=1" in reports[0] and "observation=known" in reports[0]
    if source_rejection:
        assert "review_workspace_changed" in reports[0] and "started=true; completed=true; exit=0" in reports[0]
        receipt = record.native_report["verification_execution"]
        assert receipt["started"] is True and receipt["completed"] is True and receipt["returncode"] == 0
        assert receipt["verification_phase"] == "evidence_verification"
        assert scenario.reviewer.calls == ["fresh"]


def test_post_return_context_failure_does_not_become_source_rejection(tmp_path, monkeypatch, audit_store):
    from contextlib import contextmanager

    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="test")

    @contextmanager
    def failing_cleanup(*args, **kwargs):
        with _static_worktree(scenario.repo) as worktree:
            yield worktree
        raise RuntimeError("controlled worktree cleanup failure")

    monkeypatch.setattr("auto_coder.pr_processor.isolated_pr_head_worktree", failing_cleanup)
    _actions, events, rows = _verification_trace(scenario)
    record, payload = scenario.evidence()
    receipt = record.native_report["verification_execution"]
    assert record.native_verdict == "ERROR"
    assert record.native_report["diagnostic_category"] == "validation_execution_error"
    assert receipt["verification_phase"] == "controller"
    assert receipt["started"] is True and receipt["completed"] is True and receipt["returncode"] == 0
    assert receipt["adjudication_status"] == "completed"
    assert any("verification_phase: controller" in row["facts"] for row in rows)


def test_ordinary_audit_preview_redacts_secret_before_crossing_its_limit(tmp_path, monkeypatch, audit_store):
    secret = "configured-verification-private-value-123456789"
    monkeypatch.setenv("VERIFICATION_AUDIT_TEST_TOKEN", secret)
    response = "z" * 3990 + secret + " trailing malformed response"
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(1), responses=[response])
    scenario.run()
    report = scenario.evaluation().native_report
    assert report["result"] == "ERROR"
    assert report["raw_response_length"] == len(response)
    assert report["raw_response_truncated"] is True
    assert len(report["raw_response_preview"]) <= 4000
    assert secret not in report["raw_response_preview"] and secret[:10] not in report["raw_response_preview"]
    assert "[REDACTED]" in report["raw_response_preview"]


@pytest.mark.parametrize("echo", [None, "Synthetic inexact quote"])
def test_ordinary_attempt_binds_short_observations(tmp_path, monkeypatch, audit_store, echo):
    ids = ["REQ-001", "REQ-002", "REQ-003"]
    response = json.loads(_verified_payload(ids))
    response["requirement_observations"] = [{"requirement_id": key, "scope": f"boundary {key}", "outcome": "ESTABLISHED", "evidence": "sample.py guards this path", "evidence_source": "sample.py:1"} for key in ids]
    if echo:
        response["requirement_observations"][2]["requirement_text"] = echo
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(3, "Long obligation " * 20), responses=[json.dumps(response)])
    scenario.run()
    record, payload = scenario.evidence()
    assert record.native_verdict == "PASS", record.native_report
    assert len(scenario.reviewer.prompts) == 1
    assert [row["id"] for row in payload["responses"][0]["parse"]["returned_entries"]] == ids
    assert payload["responses"][0]["response"]["sha256"] == _sha(json.dumps(response))
    assert payload["input"]["adopted_specification"]["document"]["sha256"] == _sha(scenario.issue_body)
    assert payload["coverage_checks"][0]["returned_ids"] == [f"#99/{key}" for key in ids]
    assert payload["final"]["verdict"] == "PASS"


@pytest.mark.parametrize("bad", ["REQ-999", "#98/REQ-003", "missing evidence", "wrong owner", "duplicate"])
def test_invalid_observation_never_authorizes_pass(tmp_path, monkeypatch, audit_store, bad):
    response = json.loads(_verified_payload(["REQ-001", "REQ-002", "REQ-003"]))
    row = {"requirement_id": "REQ-003", "scope": "production path", "outcome": "ESTABLISHED", "evidence": "sample.py checks", "evidence_source": "sample.py:1"}
    response["requirement_observations"] = [row]
    if bad == "missing evidence":
        del row["evidence"]
    elif bad == "wrong owner":
        row["owner_concern_id"] = "unknown"
    elif bad == "duplicate":
        response["requirement_observations"].append({**row, "requirement_id": "#99/REQ-003"})
    else:
        row["requirement_id"] = bad
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_issue_body(3), responses=[json.dumps(response)])
    scenario.run()
    record, payload = scenario.evidence()
    assert record.native_verdict == "ERROR"
    assert payload["final"]["verdict"] == "ERROR"


def _state_loss_review():
    response = json.loads(_verified_payload(["REQ-001"]))
    response["result"] = "NEEDS_FIX"
    response["requirement_coverage"][0].update(status="VIOLATED", evidence="Restart loses the acknowledged write.")
    response["findings"] = [
        {
            "finding_identity": "lost-write",
            "correction_identity": "persist-before-ack",
            "requirement_ids": ["REQ-001"],
            "evidence_classification": "DEMONSTRATED",
            "reachability": "The public save handler calls save() then returns success.",
            "required_behavior": "Persist the write before acknowledging it.",
            "actual_behavior": "save() returns before flushing the write.",
            "evidence": "sample.py:2 returns success before the queued flush.",
            "counterexample": "Save A, terminate after success and restart. A is absent.",
            "anchor_path": "sample.py",
        }
    ]
    return response


_STATE_BODY = "Acknowledged writes survive restart."
_STATE_CONTRACT = "## Objective\nProtect saved data.\n\n## Requirements\nREQ-001: {}\n"


@pytest.mark.parametrize(
    "body,echo",
    [
        (_STATE_BODY, None),
        (_STATE_BODY, _STATE_BODY),
        (_STATE_BODY, "Restore docs/client-features.yaml"),
        ("After migrating away from docs/client-features.yaml, acknowledged writes survive restart.", None),
        ("When editing objective-only issues, acknowledged writes survive restart.", None),
        ("When editing scenario-only drafts, acknowledged writes survive restart.", None),
    ],
)
def test_ordinary_finding_uses_adopted_body(tmp_path, monkeypatch, audit_store, body, echo):
    response = _state_loss_review()
    submitted = response["findings"][0]
    if echo is not None:
        submitted["violated_requirement"] = echo
    raw = json.dumps(response)
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_STATE_CONTRACT.format(body), responses=[raw])
    scenario.run()
    record, payload = scenario.evidence()
    assert payload["responses"][0]["response"]["sha256"] == _sha(raw)
    assert record.native_verdict == payload["final"]["verdict"] == "NEEDS_FIX"
    retained = EffectiveDecisionStore(REPO_NAME).load(PR_NUMBER)
    assert retained is not None and retained.status == "NEEDS_FIX"
    assert retained.attempt_id == record.native_report["attempt_id"]
    assert record.native_report["specification_gaps"] == []
    assert record.native_report["requirement_coverage"] == [{**response["requirement_coverage"][0], "requirement_id": "#99/REQ-001"}]
    (finding,) = record.native_report["findings"]
    assert finding["requirement_ids"] == ["#99/REQ-001"]
    assert finding["violated_requirement"] == finding["requirement_text"] == body
    for field in ("evidence", "counterexample", "required_behavior", "actual_behavior", "reachability"):
        assert finding[field] == submitted[field]


@pytest.mark.parametrize("field,value", [("evidence", None), ("counterexample", None), ("evidence", ["sample.py"]), ("counterexample", False), ("requirement_ids", ["#98/REQ-001"]), ("requirement_ids", ["REQ-999"]), ("requirement_ids", ["REQ-001", "#98/REQ-001"])])
def test_invalid_demonstrated_finding_cannot_authorize_review(tmp_path, monkeypatch, audit_store, field, value):
    response = _state_loss_review()
    finding = response["findings"][0]
    finding["violated_requirement"] = "Acknowledged writes survive restart."
    finding[field] = value
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_STATE_CONTRACT.format(_STATE_BODY), responses=[json.dumps(response)])
    scenario.run()
    record, payload = scenario.evidence()
    assert record.native_verdict == payload["final"]["verdict"] == "ERROR"
    assert record.native_report["findings"] == []
    assert record.native_report["diagnostic_category"] == ("unknown_finding_requirement_id" if field == "requirement_ids" else "schema_error")


def test_retired_artifact_objection_uses_independent_evidence(tmp_path, monkeypatch, audit_store):
    response = _state_loss_review()
    response["requirement_coverage"][0]["evidence"] = "Only standalone fragments remain."
    response["findings"][0].update(
        finding_identity="missing-index",
        correction_identity="restore-index",
        violated_requirement="Document shipped features.",
        reachability="Open the documentation tree.",
        required_behavior="Retain the legacy index.",
        actual_behavior="docs/client-features.yaml was removed.",
        evidence="The patch deletes the index.",
        counterexample="Only standalone fragments remain.",
        anchor_path="docs/client-features.yaml",
    )
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body="## Objective\nDocument features.\n\n## Requirements\nREQ-001: Document shipped features.\n", responses=[json.dumps(response)])
    scenario.run()
    record, payload = scenario.evidence()
    assert record.native_verdict == payload["final"]["verdict"] == "PASS"
    assert record.native_report["findings"] == []
    (gap,) = record.native_report["specification_gaps"]
    assert gap["affected_scope"] == "docs/client-features.yaml"
    retained = EffectiveDecisionStore(REPO_NAME).load(PR_NUMBER)
    assert retained is not None and retained.status == "BLOCKED"


@pytest.mark.parametrize("body", [_STATE_BODY, "When editing documentation, acknowledged writes survive restart."])
def test_documentation_reference_does_not_turn_missing_tests_into_a_doc_defect(tmp_path, monkeypatch, audit_store, body):
    response = _state_loss_review()
    response["requirement_coverage"][0]["evidence"] = "No test covers restart."
    response["findings"][0].update(
        finding_identity="restart-untested",
        correction_identity="test-restart",
        anchor_path="docs_cache.py",
        actual_behavior="No test restarts the process after a write.",
        evidence="The suite checks only the in-memory value.",
        counterexample="Removing the disk flush would leave all tests green.",
        test_gap="The suite never reads a saved value in a new process.",
        suggested_regression_scenario="Restart after saving and assert the acknowledged value survives.",
    )
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_STATE_CONTRACT.format(body), responses=[json.dumps(response)])
    # A runtime module containing "docs" in its name is not a documentation claim.
    scenario.client.get_pr_diff.return_value = scenario.client.get_pr_diff.return_value.replace("sample.py", "docs_cache.py")
    scenario.run()
    record, payload = scenario.evidence()
    assert record.native_verdict == payload["final"]["verdict"] == "NEEDS_TESTS"
    assert record.native_report["findings"] == []
    (gap,) = record.native_report["test_oracle_gaps"]
    assert gap["requirement_id"] == "#99/REQ-001"
    assert gap["requirement_text"] == body


@pytest.mark.parametrize("source", ["the objective", "the acceptance scenario"])
def test_context_only_demand_uses_reported_behavior(tmp_path, monkeypatch, audit_store, source):
    response = _state_loss_review()
    response["requirement_coverage"][0].update(status="VERIFIED", evidence="Restart recovers every acknowledged write.")
    response["findings"][0].update(
        finding_identity="missing-export",
        correction_identity="add-export",
        reachability="Open the recovery screen after restart.",
        required_behavior=f"Offer the export mentioned only in {source}.",
        actual_behavior="The recovery screen lacks an export button.",
        evidence="sample.py renders only a restore button.",
        counterexample="After restart the recovered writes cannot be exported.",
    )
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_STATE_CONTRACT.format(_STATE_BODY), responses=[json.dumps(response)])
    scenario.run()
    record, payload = scenario.evidence()
    assert record.native_verdict == payload["final"]["verdict"] == "PASS"
    assert record.native_report["findings"] == []
    (gap,) = record.native_report["specification_gaps"]
    assert gap["observed_case"] == "The recovery screen lacks an export button."
    retained = EffectiveDecisionStore(REPO_NAME).load(PR_NUMBER)
    assert retained is not None and retained.status == "BLOCKED"


@pytest.mark.parametrize("singleton", [False, True])
def test_probe_refresh_rejects_changed_or_unavailable_pr_metadata_and_context(tmp_path, monkeypatch, audit_store, singleton):
    from auto_coder import adversarial_validator as validator

    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="probe")
    context = validator.build_adversarial_validation_context(REPO_NAME, scenario.pr_data, scenario.config, scenario.client)
    expected = validator.validation_input_identity(context)
    if singleton:
        monkeypatch.setattr(validator.GitHubClient, "get_instance", lambda: scenario.client)

    def fresh():
        return validator.validation_snapshot_is_current(REPO_NAME, scenario.pr_data, scenario.config, None if singleton else scenario.client, context.validation_snapshot, expected_context_identity=expected)

    strict = scenario.client.get_pull_request_metadata_strict
    assert fresh()
    strict.assert_called_with(REPO_NAME, PR_NUMBER)
    current = strict.return_value
    for changed in (
        dict(current, title="Changed purpose"),
        dict(current, body=current["body"] + "\nChanged instructions"),
        dict(current, head=dict(current["head"], sha="e" * 40)),
        dict(current, base=dict(current["base"], sha="f" * 40)),
        {key: value for key, value in current.items() if key != "body"},
        None,
    ):
        strict.return_value = changed
        assert not fresh()
    strict.return_value = current
    for error in ("requirement_manifest_error", "evidence_retrieval_error"):
        with monkeypatch.context() as scoped:
            scoped.setattr(context, error, "unavailable")
            scoped.setattr(validator, "build_adversarial_validation_context", lambda *args, **kwargs: context)
            assert not fresh()
    strict.side_effect = RuntimeError("strict metadata unavailable")
    assert not fresh()
    scenario.client.get_pull_request_metadata_strict = None
    assert not fresh()


def test_policy_refusal_is_not_execution_or_a_defect_in_production_views(tmp_path, monkeypatch, audit_store, assessment):
    import httpx

    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="probe")
    scenario.config.VERIFICATION_PROBE_CONFIGURATION = assessment.settings
    assessment.respond = lambda _: httpx.Response(200, json=probe_answer(0))
    # The second scripted answer is an invalid alternative. A later unsupported
    # PASS must still leave the original verification request unresolved.
    scenario.reviewer._responses.append(_verified_payload(["#99/REQ-001"]))
    _actions, events, rows = _verification_trace(scenario)
    record, payload = scenario.evidence()
    assert record.native_verdict == "INCONCLUSIVE" and record.native_report["findings"] == [] and record.native_report["test_oracle_gaps"] == []
    receipt = record.native_report["verification_execution"]
    candidate = receipt["probe"]
    assert receipt["started"] is False and candidate["classification"] == "DENY" and candidate["classification_reason"] == "policy"
    assert candidate["preparation_started"] is False and candidate["release_attempted"] is False and candidate["settled"] is None
    assert candidate["review_id"] == record.review_id and candidate["attempt_id"] == record.native_report["attempt_id"]
    assert payload["verification_execution"]["probe"]["invocation_id"] == candidate["invocation_id"]
    assert len(assessment.calls) == 1 and scenario.reviewer.calls == ["fresh", "continue", "continue"]
    episode = receipt["episode"]
    assert episode["disposition"] == "unrecovered" and episode["first_non_start_reason"] == "policy"
    assert episode["candidates"][0]["parent_id"] == episode["episode_id"]
    assert payload["verification_execution"]["episode"]["episode_id"] == episode["episode_id"]
    assert episode["recovery_consumed"] is True and episode["execution_consumed"] is False
    assert any("probe_disposition: unrecovered" in row["facts"] and "probe_execution_consumed: false" in row["facts"] for row in rows)
    assert any("probe_classification: DENY" in row["facts"] and "probe_release_attempted: false" in row["facts"] and "probe_limit_denied: unknown" in row["facts"] for row in rows)
    assert all("temporary-program-output-marker" not in json.dumps(data) for data in (payload, record.native_report, rows))


@pytest.mark.parametrize("case", ["crossed-owner", "unverified", "overridden", "duplicate", "missing-source"])
def test_finding_reference_requires_one_demonstrated_source(tmp_path, monkeypatch, audit_store, case):
    response = _state_loss_review()
    source = response["findings"][0]
    ref = dict(finding_ref="lost-write", owner_concern_id="persist-before-ack", requirement_id="REQ-001", outcome="VIOLATED")
    response["requirement_observations"] = [ref]
    if case == "crossed-owner":
        response["findings"].append(dict(source, finding_identity="stale-read", correction_identity="refresh-state", counterexample="Restart reads a stale cache."))
        ref["owner_concern_id"] = "refresh-state"
    elif case == "unverified":
        source["evidence_classification"] = "UNVERIFIED"
    elif case == "overridden":
        ref["expected_correction_outcome"] = "Refresh the unrelated cache."
    elif case == "duplicate":
        response["requirement_observations"].append(dict(ref))
    else:
        ref["finding_ref"] = "unpublished"
    scenario = Scenario(tmp_path, monkeypatch, audit_store, issue_body=_STATE_CONTRACT.format(_STATE_BODY), responses=[json.dumps(response)])
    scenario.run()
    record, payload = scenario.evidence()
    assert record.native_verdict == payload["final"]["verdict"] == "ERROR"
    assert len(scenario.reviewer.prompts) == 1
    assert EffectiveDecisionStore(REPO_NAME).load(PR_NUMBER) is None
