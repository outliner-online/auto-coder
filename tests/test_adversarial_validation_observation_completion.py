import json

from auto_coder.adversarial_validator import (
    _unfinished_observation_targets,
    _validate_targeted_observation_results,
)
from auto_coder.reviewer_session_registry import RequirementObservation


def observation(requirement: str, identity: str, *, outcome: str = "UNINSPECTED", evidence: str = "") -> RequirementObservation:
    return RequirementObservation(
        observation_id=identity,
        requirement_id=requirement,
        requirement_text=f"{requirement}: required behavior",
        scope=f"boundary for {identity}",
        scope_anchor=f"anchor for {identity}",
        outcome=outcome,
        evidence=evidence,
        evidence_source="repository inspection" if evidence else "",
        remaining_question="Does the boundary preserve the required behavior?" if outcome not in {"ESTABLISHED", "VIOLATED"} else "",
    )


def test_selection_skips_terminal_and_equivalent_attempts_without_starving_later_work():
    already_tried = observation("#3040/REQ-001", "obs_00000000000000000001", evidence="same source evidence")
    retained = [observation("#3040/REQ-001", "obs_00000000000000000001", evidence="same source evidence")]
    complete = observation("#3040/REQ-002", "obs_00000000000000000002", outcome="ESTABLISHED", evidence="passing production-boundary check")
    unexamined = observation("#3040/REQ-003", "obs_00000000000000000003")

    selected = _unfinished_observation_targets([already_tried, complete, unexamined], retained)

    assert [(item.requirement_id, item.observation_id) for item in selected] == [("#3040/REQ-003", "obs_00000000000000000003")]


def test_targeted_results_are_confined_to_selected_requirement_boundary():
    selected = observation("#3040/REQ-001", "obs_00000000000000000001")
    result = observation("#3040/REQ-001", "obs_00000000000000000001", outcome="ESTABLISHED", evidence="focused execution passed")
    assert _validate_targeted_observation_results([selected], [result]) is None

    other = observation("#3040/REQ-002", "obs_00000000000000000002", outcome="ESTABLISHED", evidence="unselected helper passed")
    assert _validate_targeted_observation_results([selected], [other]) == "targeted result included unselected observation obs_00000000000000000002"

    changed_scope = observation("#3040/REQ-001", "obs_00000000000000000001", outcome="ESTABLISHED", evidence="focused execution passed")
    changed_scope.scope = "a different production boundary"
    assert _validate_targeted_observation_results([selected], [changed_scope]) == "targeted result changed the selected boundary for obs_00000000000000000001"


def test_parser_distinguishes_deferred_and_exhausted_targeted_verification():
    from auto_coder.adversarial_validator import parse_adversarial_validation_response

    deferred = observation("#3040/REQ-003", "obs_00000000000000000003")
    payload = {
        "result": "INCONCLUSIVE",
        "summary": "verification remains open",
        "requirement_coverage": [{"requirement_id": deferred.requirement_id, "status": "UNVERIFIED", "evidence": "focused runner unavailable"}],
        "requirement_observations": [
            {
                "observation_id": deferred.observation_id,
                "requirement_id": deferred.requirement_id,
                "requirement_text": deferred.requirement_text,
                "scope": deferred.scope,
                "scope_anchor": deferred.scope_anchor,
                "outcome": deferred.outcome,
                "remaining_question": deferred.remaining_question,
                "targeted_verification_status": "DEFERRED",
                "targeted_verification_detail": "runner is temporarily unavailable",
                "targeted_verification_next_step": "Run the focused restart check when the runner returns.",
            }
        ],
        "decision_critical_evidence_gaps": [
            {
                "requirement_id": deferred.requirement_id,
                "evidence_needed": deferred.remaining_question,
                "recovery_attempts": ["focused runner unavailable"],
            }
        ],
    }

    parsed = parse_adversarial_validation_response(json.dumps(payload))

    assert parsed.requirement_observations[0].targeted_verification_status == "DEFERRED"
    assert parsed.requirement_observations[0].targeted_verification_next_step.startswith("Run the focused restart")

    payload["requirement_observations"][0]["targeted_verification_status"] = "EXHAUSTED"
    exhausted_with_next_step = parse_adversarial_validation_response(json.dumps(payload))
    assert exhausted_with_next_step.result == "ERROR"
