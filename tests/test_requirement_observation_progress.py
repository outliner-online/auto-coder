import json

from auto_coder.adversarial_validator import (
    _merge_requirement_observations,
    _observation_identity,
    parse_adversarial_validation_response,
)
from auto_coder.reviewer_session_registry import (
    RequirementObservation,
    ReviewerSession,
    ReviewerSessionRegistry,
)


def _response(observations: list[dict[str, str]]) -> str:
    return json.dumps(
        {
            "result": "PASS",
            "summary": "scoped review complete",
            "requirement_coverage": [{"requirement_id": "#3039/REQ-003", "status": "VERIFIED", "evidence": "current production path"}],
            "requirement_observations": observations,
            "findings": [],
            "test_oracle_gaps": [],
            "evidence_recovery": [],
            "decision_critical_evidence_gaps": [],
            "specification_gaps": [],
            "unexplained_changes": [],
            "thread_dispositions": [],
        }
    )


def test_parser_retains_partial_question_and_rejects_forged_identity() -> None:
    item = {
        "requirement_id": "#3039/REQ-003",
        "requirement_text": "Persist accepted observations.",
        "scope": "reservation to offer recovery",
        "outcome": "PARTIAL",
        "evidence": "reservation is durable",
        "evidence_source": "tests/test_recovery.py::test_reservation",
        "remaining_question": "Does offer recovery preserve the reservation?",
        "limiting_condition": "offer projection was unavailable",
        "carry_forward_basis": "",
    }
    parsed = parse_adversarial_validation_response(_response([item]))
    assert parsed.requirement_observations[0].observation_id == _observation_identity(item["requirement_id"], item["scope"])
    assert parsed.requirement_observations[0].remaining_question == item["remaining_question"]

    item["observation_id"] = "obs_forged"
    rejected = parse_adversarial_validation_response(_response([item]))
    assert (rejected.result, rejected.diagnostic_category) == ("ERROR", "schema_error")


def test_registry_reloads_progress_across_provider_transports(tmp_path) -> None:
    path = tmp_path / "reviewers.json"
    registry = ReviewerSessionRegistry(path)
    observation = RequirementObservation(
        observation_id="obs_publication",
        requirement_id="#3039/REQ-003",
        requirement_text="Persist accepted observations.",
        scope="publication recovery",
        outcome="ESTABLISHED",
        evidence="production restart test passed",
        evidence_source="test_publication_restart",
        observed_head_sha="head-1",
        validation_snapshot="snapshot-1",
    )
    registry.save(
        ReviewerSession(
            repository="owner/repo",
            pr_number=12,
            backend_name="first",
            backend_type="cloud",
            model_name="model-a",
            requirement_observations=[observation],
        )
    )

    reopened = ReviewerSessionRegistry(path)
    sessions = reopened.sessions_for_pr("owner/repo", 12)
    assert len(sessions) == 1
    assert sessions[0].session_id == ""
    assert sessions[0].requirement_observations == [observation]


def test_duplicate_and_conflicting_delivery_preserve_truth() -> None:
    positive = RequirementObservation(
        observation_id="obs_scope",
        requirement_id="#3039/REQ-005",
        scope="shared ordering",
        outcome="ESTABLISHED",
        evidence="ordering trace A",
        evidence_source="trace-a",
        observed_head_sha="head-2",
    )
    contrary = RequirementObservation(
        observation_id="obs_scope",
        requirement_id="#3039/REQ-005",
        scope="shared ordering",
        outcome="VIOLATED",
        evidence="ordering trace B",
        evidence_source="trace-b",
        observed_head_sha="head-2",
    )

    merged = _merge_requirement_observations([positive], [positive], [contrary])
    assert [(item.outcome, item.evidence_source) for item in merged] == [
        ("ESTABLISHED", "trace-a"),
        ("VIOLATED", "trace-b"),
    ]
