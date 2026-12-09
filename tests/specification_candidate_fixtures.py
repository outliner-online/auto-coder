"""Content-only candidate responses, independent of the production renderer."""


def author_content(obligation: str, scenario: str, *, non_goals: str, guidance: str, requirement_id: str = "REQ-001") -> dict[str, object]:
    return {
        "requirements": [{"id": requirement_id, "text": obligation}],
        "acceptance_scenarios": [{"requirement_ids": [requirement_id], "text": scenario}],
        "non_goals": non_goals,
        "implementation_guidance": guidance,
    }
