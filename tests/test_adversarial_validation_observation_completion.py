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
