import json
from dataclasses import replace
from unittest.mock import MagicMock, patch

from auto_coder.adversarial_validator import (
    AdversarialValidationContext,
    IssueRequirement,
    _bind_requirement_observations,
    _merge_requirement_observations,
    _observation_identity,
    parse_adversarial_validation_response,
    run_adversarial_validation,
)
from auto_coder.automation_config import AutomationConfig
from auto_coder.reviewer_session_registry import (
    RequirementObservation,
    ReviewerSession,
    ReviewerSessionRegistry,
)


def _response(observations: list[dict[str, str]], requirement_id: str = "#3039/REQ-003") -> str:
    return json.dumps(
        {
            "result": "PASS",
            "summary": "scoped review complete",
            "requirement_coverage": [{"requirement_id": requirement_id, "status": "VERIFIED", "evidence": "current production path"}],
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


def test_retained_observation_identity_survives_scope_paraphrase() -> None:
    original_scope = "recovery after publication before settlement"
    retained_id = _observation_identity("#3039/REQ-003", original_scope)
    paraphrased = {
        "observation_id": retained_id,
        "requirement_id": "#3039/REQ-003",
        "requirement_text": "Persist accepted observations.",
        "scope": original_scope,
        "scope_anchor": original_scope,
        "scope_description": "between publication and settlement, recovery succeeds",
        "outcome": "ESTABLISHED",
        "evidence": "the publication restart test passed",
        "evidence_source": "tests/test_recovery.py::test_publication_restart",
        "remaining_question": "",
        "limiting_condition": "",
        "carry_forward_basis": "implementation and runtime dependencies are unchanged",
    }

    parsed = parse_adversarial_validation_response(_response([paraphrased]))

    assert parsed.result == "PASS"
    assert parsed.requirement_observations[0].observation_id == retained_id


def test_ordinary_review_rejects_unmatched_prior_evidence_without_assigning_current_origin(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-004", "Retain earlier execution evidence with its original inputs.")
    context = AdversarialValidationContext(
        pr_title="Reject unsupported carry-forward",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3039 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-current",
        requirement_manifest_identity="manifest-current",
    )
    scope = "publication recovery"
    unsupported = {
        "observation_id": _observation_identity(requirement.requirement_id, scope),
        "requirement_id": requirement.requirement_id,
        "requirement_text": requirement.text,
        "scope": scope,
        "scope_anchor": scope,
        "outcome": "ESTABLISHED",
        "evidence": "a claimed earlier execution passed",
        "evidence_source": "tests/test_recovery.py::test_restart",
        "evidence_origin_id": "evidence_aaaaaaaaaaaaaaaaaaaa",
        "remaining_question": "",
        "limiting_condition": "",
        "reuses_prior_evidence": True,
        "carry_forward_basis": "the current diff does not affect recovery",
    }
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
    manager._last_session_id = "provider"
    registry = ReviewerSessionRegistry(tmp_path / "sessions.json")

    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch(
            "auto_coder.adversarial_validator.run_llm_prompt",
            return_value=_response([unsupported], requirement.requirement_id),
        ),
    ):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-current"}, "base": {"sha": "base-current"}},
            AutomationConfig(),
            backend_manager=manager,
            session_registry=registry,
        )

    assert result.result == "ERROR"
    assert result.diagnostic_category == "requirement_observation_admission_failed"
    assert result.diagnostic_reason == f"observation {unsupported['observation_id']} does not identify retained evidence to carry forward"
    assert result.requirement_observations == []
    reopened = ReviewerSessionRegistry(registry.path)
    assert reopened.sessions_for_pr("owner/repo", 3039)[0].requirement_observations == []


def test_ordinary_review_cannot_promote_partial_retained_execution_during_carry_forward(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-004", "Retain earlier execution evidence with its original facts.")
    context = AdversarialValidationContext(
        pr_title="Preserve retained execution facts",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3039 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    scope = "publication recovery"
    partial = {
        "requirement_id": requirement.requirement_id,
        "requirement_text": requirement.text,
        "scope": scope,
        "scope_anchor": scope,
        "outcome": "PARTIAL",
        "evidence": "only the publication write was inspected",
        "evidence_source": "tests/test_recovery.py::test_restart",
        "remaining_question": "Does restart restore the publication?",
        "limiting_condition": "restart execution was unavailable",
        "reuses_prior_evidence": False,
        "carry_forward_basis": "",
    }
    path = tmp_path / "sessions.json"
    first_manager = MagicMock()
    first_manager.get_current_backend_identity.return_value = ("first", "codex", "strong")
    first_manager._last_session_id = "provider-a"
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([partial], requirement.requirement_id)),
    ):
        first = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=first_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    retained = first.requirement_observations[0]
    assert retained.targeted_verification_status == "DEFERRED"
    assert "did not finish" in retained.targeted_verification_detail
    assert "exact remaining question" in retained.targeted_verification_next_step

    promoted = {
        **partial,
        "observation_id": retained.observation_id,
        "evidence_origin_id": retained.evidence_origin_id,
        "outcome": "ESTABLISHED",
        "evidence": "restart passed",
        "remaining_question": "",
        "limiting_condition": "",
        "reuses_prior_evidence": True,
        "carry_forward_basis": "the current diff does not affect publication recovery",
    }
    promoted["requirement_id"] = "REQ-004"
    for field in ("requirement_text", "scope", "scope_anchor"):
        del promoted[field]
    second_manager = MagicMock()
    second_manager.get_current_backend_identity.return_value = ("second", "codex", "strong")
    second_manager._last_session_id = "provider-b"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-b"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([promoted], requirement.requirement_id)),
    ):
        second = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-b"}, "base": {"sha": "base-b"}},
            AutomationConfig(),
            backend_manager=second_manager,
            session_registry=ReviewerSessionRegistry(path),
        )

    carried = second.requirement_observations[0]
    assert (carried.outcome, carried.evidence) == ("PARTIAL", partial["evidence"])
    assert carried.remaining_question == partial["remaining_question"]
    assert carried.limiting_condition == partial["limiting_condition"]
    assert (carried.observed_head_sha, carried.observed_base_sha, carried.validation_snapshot) == ("head-a", "base-a", "snapshot-a")
    assert carried.assessment_head_sha == "head-b"

    final_manager = MagicMock()
    final_manager.get_current_backend_identity.return_value = ("final", "codex", "strong")
    final_manager._last_session_id = "provider-c"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([], requirement.requirement_id)) as invoke,
    ):
        run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=final_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    prompt = invoke.call_args.args[0]
    assert "only the publication write was inspected" in prompt
    assert "Does restart restore the publication?" in prompt
    assert "restart execution was unavailable" in prompt
    assert '"assessment_head_sha": "head-b"' in prompt
    assert "restart passed" not in prompt


def test_ordinary_review_keeps_changed_scope_correspondence_undecided_after_restart(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-001", "Keep retained observation boundaries distinct.")
    context = AdversarialValidationContext(
        pr_title="Retain ambiguous boundary question",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3039 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    canonical_scope = "recovery after publication"
    original = {
        "requirement_id": requirement.requirement_id,
        "requirement_text": requirement.text,
        "scope": canonical_scope,
        "scope_anchor": "publication recovery boundary",
        "outcome": "ESTABLISHED",
        "evidence": "publication recovery passed",
        "evidence_source": "tests/test_recovery.py::test_publication",
        "remaining_question": "",
        "limiting_condition": "",
        "reuses_prior_evidence": False,
        "carry_forward_basis": "",
    }
    path = tmp_path / "sessions.json"
    first_manager = MagicMock()
    first_manager.get_current_backend_identity.return_value = ("first", "codex", "strong")
    first_manager._last_session_id = "provider-a"
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([original], requirement.requirement_id)),
    ):
        first = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=first_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    retained = first.requirement_observations[0]

    ambiguous = {
        **original,
        "observation_id": retained.observation_id,
        "evidence_origin_id": retained.evidence_origin_id,
        "scope": "recovery before publication",
        "reuses_prior_evidence": True,
        "carry_forward_basis": "the current diff does not affect publication recovery",
    }
    second_manager = MagicMock()
    second_manager.get_current_backend_identity.return_value = ("second", "codex", "strong")
    second_manager._last_session_id = "provider-b"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-b"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([ambiguous], requirement.requirement_id)),
    ):
        second = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-b"}, "base": {"sha": "base-b"}},
            AutomationConfig(),
            backend_manager=second_manager,
            session_registry=ReviewerSessionRegistry(path),
        )

    assessed = second.requirement_observations[0]
    assert assessed.outcome == "UNDECIDED"
    assert assessed.scope == canonical_scope
    assert assessed.scope_description == "recovery before publication"
    assert assessed.remaining_question == "Does submitted scope 'recovery before publication' denote the retained boundary 'recovery after publication'?"
    assert assessed.limiting_condition == "The submitted canonical scope changed without controller-owned boundary correspondence."
    assert assessed.evidence == retained.evidence
    assert assessed.observed_head_sha == "head-a"
    assert assessed.assessment_head_sha == "head-b"

    final_manager = MagicMock()
    final_manager.get_current_backend_identity.return_value = ("final", "codex", "strong")
    final_manager._last_session_id = "provider-c"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([], requirement.requirement_id)) as invoke,
    ):
        run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=final_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    prompt = invoke.call_args.args[0]
    assert '"outcome": "UNDECIDED"' in prompt
    assert "Does submitted scope 'recovery before publication' denote the retained boundary 'recovery after publication'?" in prompt
    assert "The submitted canonical scope changed without controller-owned boundary correspondence." in prompt


def test_ordinary_review_keeps_current_impact_uncertainty_when_reusing_established_history(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-004", "Keep historical execution separate from current impact assessment.")
    context = AdversarialValidationContext(
        pr_title="Retain current impact uncertainty",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3039 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    scope = "publication recovery"
    established = {
        "requirement_id": requirement.requirement_id,
        "requirement_text": requirement.text,
        "scope": scope,
        "scope_anchor": scope,
        "outcome": "ESTABLISHED",
        "evidence": "head A restart passed",
        "evidence_source": "tests/test_recovery.py::test_restart",
        "remaining_question": "",
        "limiting_condition": "",
        "reuses_prior_evidence": False,
        "carry_forward_basis": "",
    }
    path = tmp_path / "sessions.json"
    first_manager = MagicMock()
    first_manager.get_current_backend_identity.return_value = ("first", "codex", "strong")
    first_manager._last_session_id = "provider-a"
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([established], requirement.requirement_id)),
    ):
        first = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=first_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    retained = first.requirement_observations[0]

    uncertain = {
        **established,
        "observation_id": retained.observation_id,
        "evidence_origin_id": retained.evidence_origin_id,
        "outcome": "UNDECIDED",
        "evidence": "head B inspection reached the publication enqueue boundary",
        "evidence_source": "trace/head-b-publication-ordering",
        "remaining_question": "Does the head B ordering change affect publication recovery?",
        "limiting_condition": "shared ordering impact was not established",
        "reuses_prior_evidence": True,
        "carry_forward_basis": "",
    }
    second_manager = MagicMock()
    second_manager.get_current_backend_identity.return_value = ("second", "codex", "strong")
    second_manager._last_session_id = "provider-b"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-b"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([uncertain], requirement.requirement_id)),
    ):
        second = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-b"}, "base": {"sha": "base-b"}},
            AutomationConfig(),
            backend_manager=second_manager,
            session_registry=ReviewerSessionRegistry(path),
        )

    assessed = second.requirement_observations[0]
    assert assessed.outcome == "UNDECIDED"
    assert assessed.remaining_question == uncertain["remaining_question"]
    assert assessed.limiting_condition == uncertain["limiting_condition"]
    assert assessed.evidence == retained.evidence
    assert assessed.evidence_source == retained.evidence_source
    assert assessed.assessment_evidence == uncertain["evidence"]
    assert assessed.assessment_evidence_source == uncertain["evidence_source"]
    assert assessed.evidence_outcome == "ESTABLISHED"
    assert assessed.observed_head_sha == "head-a"
    assert assessed.assessment_head_sha == "head-b"

    final_manager = MagicMock()
    final_manager.get_current_backend_identity.return_value = ("final", "codex", "strong")
    final_manager._last_session_id = "provider-c"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([], requirement.requirement_id)) as invoke,
    ):
        run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=final_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    prompt = invoke.call_args.args[0]
    assert '"outcome": "UNDECIDED"' in prompt
    assert uncertain["remaining_question"] in prompt
    assert uncertain["limiting_condition"] in prompt
    assert '"observed_head_sha": "head-a"' in prompt
    assert '"assessment_head_sha": "head-b"' in prompt
    assert retained.evidence in prompt
    assert retained.evidence_source in prompt
    assert uncertain["evidence"] in prompt
    assert uncertain["evidence_source"] in prompt

    reassessment = {
        **established,
        "observation_id": retained.observation_id,
        "evidence_origin_id": retained.evidence_origin_id,
        "reuses_prior_evidence": True,
        "carry_forward_basis": "current inspection found no implementation, runtime, ordering, or evidence dependency change",
    }
    reassessment_manager = MagicMock()
    reassessment_manager.get_current_backend_identity.return_value = ("reassessment", "codex", "strong")
    reassessment_manager._last_session_id = "provider-d"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([reassessment], requirement.requirement_id)),
    ):
        reassessed = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=reassessment_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    carried = reassessed.requirement_observations[0]
    assert reassessed.result == "PASS"
    assert carried.outcome == "ESTABLISHED"
    assert carried.evidence_outcome == "ESTABLISHED"
    assert carried.evidence_origin_id == retained.evidence_origin_id
    assert carried.observed_head_sha == "head-a"
    assert carried.assessment_head_sha == "head-c"

    history_manager = MagicMock()
    history_manager.get_current_backend_identity.return_value = ("history", "codex", "strong")
    history_manager._last_session_id = "provider-e"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-d"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([], requirement.requirement_id)) as history_invoke,
    ):
        run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-d"}, "base": {"sha": "base-d"}},
            AutomationConfig(),
            backend_manager=history_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    history_prompt = history_invoke.call_args.args[0]
    assert uncertain["remaining_question"] in history_prompt
    assert '"outcome": "UNDECIDED"' in history_prompt
    assert '"evidence_outcome": "ESTABLISHED"' in history_prompt


def test_retained_identity_separates_sibling_scope_and_requires_justified_carry_forward() -> None:
    requirement = IssueRequirement("#3039/REQ-001", "Keep observation boundaries distinct.")
    retained = RequirementObservation(
        observation_id=_observation_identity(requirement.requirement_id, "publication recovery"),
        requirement_id=requirement.requirement_id,
        requirement_text=requirement.text,
        scope="recovery after publication",
        scope_anchor="publication recovery",
        outcome="ESTABLISHED",
        evidence="publication restart passed",
        evidence_source="test_publication_restart@head-a",
        observed_head_sha="head-a",
        observed_base_sha="base-a",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    sibling = replace(retained, scope="recovery after reservation", scope_anchor="reservation recovery")
    assert (
        _bind_requirement_observations(
            [sibling],
            [requirement],
            [retained],
            head_sha="head-b",
            base_sha="base-b",
            validation_snapshot="snapshot-b",
            manifest_identity="manifest-a",
            provenance="review-b",
            concern_owners={"compound-recovery": {requirement.requirement_id}},
        )
        is None
    )
    assert sibling.observation_id == _observation_identity(
        requirement.requirement_id,
        "reservation recovery",
    )


def test_observation_correction_owner_must_be_admitted_and_is_immutable() -> None:
    requirement = IssueRequirement("#3039/REQ-001", "Keep correction ownership exact.")
    retained = RequirementObservation(
        observation_id=_observation_identity(requirement.requirement_id, "recovery-a"),
        owner_concern_id="compound-recovery",
        requirement_id=requirement.requirement_id,
        requirement_text=requirement.text,
        scope="recovery A",
        scope_anchor="recovery-a",
        outcome="ESTABLISHED",
        evidence="recovery A passes",
        evidence_source="test-a",
    )
    arguments = dict(
        head_sha="head-a",
        base_sha="base-a",
        validation_snapshot="snapshot-a",
        manifest_identity="manifest-a",
        provenance="review-a",
        concern_owners={"compound-recovery": {requirement.requirement_id}},
    )
    assert _bind_requirement_observations([retained], [requirement], **arguments) is None

    fabricated = replace(retained, owner_concern_id="unowned-correction")
    assert _bind_requirement_observations([fabricated], [requirement], **arguments) == f"observation {retained.observation_id} concern identity 'unowned-correction' " f"does not own {requirement.requirement_id}"
    rebound = replace(retained, owner_concern_id="other-correction")
    rebound_arguments = {**arguments, "concern_owners": {"other-correction": {requirement.requirement_id}}}
    assert _bind_requirement_observations([rebound], [requirement], [retained], **rebound_arguments) == f"observation {retained.observation_id} does not preserve its retained correction owner"

    copied_anchor = replace(
        retained,
        scope="post-publication recovery",
    )
    assert (
        _bind_requirement_observations(
            [copied_anchor],
            [requirement],
            [retained],
            head_sha="head-a",
            base_sha="base-a",
            validation_snapshot="snapshot-a",
            manifest_identity="manifest-a",
            provenance="review-b",
            concern_owners={"compound-recovery": {requirement.requirement_id}},
        )
        is None
    )
    assert copied_anchor.observation_id == retained.observation_id
    assert copied_anchor.scope == retained.scope
    assert copied_anchor.scope_description == "post-publication recovery"
    assert copied_anchor.outcome == "UNDECIDED"
    assert "Does submitted scope" in copied_anchor.remaining_question

    unjustified = replace(
        retained,
        scope_description="post-publication recovery",
        reuses_prior_evidence=True,
    )
    assert (
        _bind_requirement_observations(
            [unjustified],
            [requirement],
            [retained],
            head_sha="head-b",
            base_sha="base-b",
            validation_snapshot="snapshot-b",
            manifest_identity="manifest-a",
            provenance="review-b",
            concern_owners={"compound-recovery": {requirement.requirement_id}},
        )
        == f"observation {retained.observation_id} requires a current carry-forward basis"
    )


def test_carry_forward_matches_older_evidence_not_latest_scope_record() -> None:
    requirement = IssueRequirement("#3039/REQ-004", "Retain earlier evidence as history.")
    old = RequirementObservation(
        observation_id=_observation_identity(requirement.requirement_id, "publication"),
        requirement_id=requirement.requirement_id,
        requirement_text=requirement.text,
        scope="publication",
        scope_anchor="publication",
        outcome="ESTABLISHED",
        evidence="old execution passed",
        evidence_source="run-a",
        observed_head_sha="head-a",
        observed_base_sha="base-a",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    newer = replace(old, evidence="new execution passed", evidence_source="run-b", observed_head_sha="head-b")
    submitted = replace(old, reuses_prior_evidence=True)
    arguments = dict(head_sha="head-c", base_sha="base-c", validation_snapshot="snapshot-c", manifest_identity="manifest-a", provenance="review-c")
    assert _bind_requirement_observations([submitted], [requirement], [old, newer], **arguments) == f"observation {old.observation_id} requires a current carry-forward basis"
    submitted.carry_forward_basis = "current dependencies inspected and unaffected"
    assert _bind_requirement_observations([submitted], [requirement], [old, newer], **arguments) is None
    assert (submitted.observed_head_sha, submitted.observed_base_sha, submitted.validation_snapshot) == ("head-a", "base-a", "snapshot-a")
    assert submitted.assessment_head_sha == "head-c"


def test_rephrased_execution_evidence_keeps_its_origin() -> None:
    requirement = IssueRequirement("#3039/REQ-004", "Retain earlier evidence as history.")
    old = RequirementObservation(
        observation_id=_observation_identity(requirement.requirement_id, "publication"),
        requirement_id=requirement.requirement_id,
        requirement_text=requirement.text,
        scope="publication",
        scope_anchor="publication",
        outcome="ESTABLISHED",
        evidence="restart test passed",
        evidence_source="immutable-run-a",
        observed_head_sha="head-a",
        observed_base_sha="base-a",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    submitted = replace(old, evidence="the restart execution succeeded", reuses_prior_evidence=True)
    arguments = dict(head_sha="head-b", base_sha="base-b", validation_snapshot="snapshot-b", manifest_identity="manifest-a", provenance="review-b")
    assert _bind_requirement_observations([submitted], [requirement], [old], **arguments) == f"observation {old.observation_id} requires a current carry-forward basis"
    submitted.carry_forward_basis = "current dependencies were inspected and are unaffected"
    assert _bind_requirement_observations([submitted], [requirement], [old], **arguments) is None
    assert submitted.evidence == old.evidence
    assert (submitted.observed_head_sha, submitted.observed_base_sha, submitted.validation_snapshot) == ("head-a", "base-a", "snapshot-a")
    assert submitted.assessment_head_sha == "head-b"


def test_ordinary_review_separates_sibling_reusing_retained_identity_after_restart(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-001", "Keep observation boundaries distinct across paraphrases.")
    context = AdversarialValidationContext(
        pr_title="Stable observation identity",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3039 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    original_scope = "recovery after publication"
    retained_id = _observation_identity(requirement.requirement_id, original_scope)
    original = {
        "requirement_id": requirement.requirement_id,
        "requirement_text": requirement.text,
        "scope": original_scope,
        "scope_anchor": original_scope,
        "outcome": "ESTABLISHED",
        "evidence": "publication restart passed",
        "evidence_source": "test_publication_restart@head-a",
        "remaining_question": "",
        "limiting_condition": "",
        "carry_forward_basis": "",
    }
    path = tmp_path / "sessions.json"

    first_manager = MagicMock()
    first_manager.get_current_backend_identity.return_value = ("first", "codex", "strong")
    first_manager._last_session_id = "provider-a"
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch(
            "auto_coder.adversarial_validator.run_llm_prompt",
            return_value=_response([original], requirement.requirement_id),
        ),
    ):
        first = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=first_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    assert first.result == "PASS"

    sibling = {
        **original,
        "observation_id": retained_id,
        "scope": "recovery after reservation before offer",
        "scope_anchor": "reservation-to-offer recovery",
        "evidence": "reservation restart passed",
        "evidence_source": "test_reservation_restart@head-b",
    }
    second_manager = MagicMock()
    second_manager.get_current_backend_identity.return_value = ("second", "codex", "strong")
    second_manager._last_session_id = "provider-b"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-b"),
        ),
        patch(
            "auto_coder.adversarial_validator.run_llm_prompt",
            return_value=_response([sibling], requirement.requirement_id),
        ),
    ):
        separated = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-b"}, "base": {"sha": "base-b"}},
            AutomationConfig(),
            backend_manager=second_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    sibling_id = _observation_identity(requirement.requirement_id, sibling["scope_anchor"])
    assert separated.result == "PASS"
    assert separated.requirement_observations[0].observation_id == sibling_id
    assert separated.requirement_observations[0].scope_anchor == sibling["scope_anchor"]

    ambiguous_reuse = {
        **original,
        "observation_id": retained_id,
        "scope": "recovery after reservation before offer",
        "scope_anchor": original_scope,
        "evidence": "reservation restart appeared successful",
        "evidence_source": "test_reservation_restart@head-b",
    }
    ambiguous_manager = MagicMock()
    ambiguous_manager.get_current_backend_identity.return_value = ("ambiguous", "codex", "strong")
    ambiguous_manager._last_session_id = "provider-ambiguous"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-b"),
        ),
        patch(
            "auto_coder.adversarial_validator.run_llm_prompt",
            return_value=_response([ambiguous_reuse], requirement.requirement_id),
        ),
    ):
        ambiguous = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-b"}, "base": {"sha": "base-b"}},
            AutomationConfig(),
            backend_manager=ambiguous_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    assert ambiguous.result == "INCONCLUSIVE"
    assert ambiguous.requirement_observations[0].observation_id == retained_id
    assert ambiguous.requirement_observations[0].outcome == "UNDECIDED"
    assert "recovery after reservation before offer" in ambiguous.requirement_observations[0].remaining_question

    paraphrase = {
        **original,
        "observation_id": retained_id,
        "scope": original_scope,
        "scope_anchor": original_scope,
        "scope_description": "post-publication recovery",
        "reuses_prior_evidence": True,
        "carry_forward_basis": "the current diff, tests, runtime configuration, and shared ordering do not affect publication recovery",
    }
    third_manager = MagicMock()
    third_manager.get_current_backend_identity.return_value = ("third", "codex", "strong")
    third_manager._last_session_id = "provider-c"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch(
            "auto_coder.adversarial_validator.run_llm_prompt",
            return_value=_response([paraphrase], requirement.requirement_id),
        ),
    ):
        accepted = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=third_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    assert accepted.result == "PASS"
    assert accepted.requirement_observations[0].observation_id == retained_id
    assert accepted.requirement_observations[0].scope == original_scope
    assert accepted.requirement_observations[0].scope_description == "post-publication recovery"

    conflict = {
        **original,
        "observation_id": retained_id,
        "outcome": "VIOLATED",
        "evidence": "current publication trace contradicts the earlier successful execution",
        "evidence_source": "trace_publication_failure@head-c",
    }
    conflict_manager = MagicMock()
    conflict_manager.get_current_backend_identity.return_value = ("conflict", "codex", "strong")
    conflict_manager._last_session_id = "provider-conflict"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch(
            "auto_coder.adversarial_validator.run_llm_prompt",
            return_value=_response([conflict], requirement.requirement_id),
        ),
    ):
        conflicted = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=conflict_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    assert conflicted.result == "INCONCLUSIVE"
    assert conflicted.diagnostic_category == "conflicting_current_requirement_observations"
    assert conflicted.requirement_coverage[0].status == "UNVERIFIED"
    assert "Current scoped observations disagree" in conflicted.requirement_coverage[0].evidence
    assert conflicted.requirement_observations[0].observation_id == retained_id
    assert conflicted.requirement_observations[0].outcome == "VIOLATED"

    restarted_manager = MagicMock()
    restarted_manager.get_current_backend_identity.return_value = ("restarted", "codex", "strong")
    restarted_manager._last_session_id = "provider-restarted"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch(
            "auto_coder.adversarial_validator.run_llm_prompt",
            return_value=_response([], requirement.requirement_id),
        ) as restarted_invoke,
    ):
        restarted = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=restarted_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    assert restarted.result == "INCONCLUSIVE"
    assert restarted.requirement_coverage[0].status == "UNVERIFIED"
    restarted_prompt = restarted_invoke.call_args.args[0]
    assert "publication restart passed" in restarted_prompt
    assert "current publication trace contradicts the earlier successful execution" in restarted_prompt

    final_manager = MagicMock()
    final_manager.get_current_backend_identity.return_value = ("final", "codex", "strong")
    final_manager._last_session_id = "provider-d"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-d"),
        ),
        patch(
            "auto_coder.adversarial_validator.run_llm_prompt",
            return_value=_response([], requirement.requirement_id),
        ) as final_invoke,
    ):
        final = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-d"}, "base": {"sha": "base-d"}},
            AutomationConfig(),
            backend_manager=final_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    prompt = final_invoke.call_args.args[0]
    assert final.result == "PASS"
    assert retained_id in prompt
    assert sibling_id in prompt
    assert "publication restart passed" in prompt
    assert "reservation restart passed" in prompt
    assert "Does submitted scope" in prompt
    assert "post-publication recovery" in prompt
    assert "current publication trace contradicts the earlier successful execution" in prompt
    assert '"outcome": "ESTABLISHED"' in prompt
    assert '"outcome": "VIOLATED"' in prompt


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


def test_ordinary_review_binds_fresh_execution_with_repeated_source_to_current_inputs(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-004", "Retain execution evidence with its actual inputs.")
    context = AdversarialValidationContext(
        pr_title="Bind observation execution inputs",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3039 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    scope = "publication recovery"
    source = "tests/test_recovery.py::test_publication_restart"
    original = {
        "requirement_id": requirement.requirement_id,
        "requirement_text": requirement.text,
        "scope": scope,
        "scope_anchor": scope,
        "outcome": "ESTABLISHED",
        "evidence": "execution on head A passed",
        "evidence_source": source,
        "remaining_question": "",
        "limiting_condition": "",
        "reuses_prior_evidence": False,
        "carry_forward_basis": "",
    }
    path = tmp_path / "sessions.json"

    first_manager = MagicMock()
    first_manager.get_current_backend_identity.return_value = ("first", "codex", "strong")
    first_manager._last_session_id = "provider-a"
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([original], requirement.requirement_id)),
    ):
        first = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=first_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    assert first.result == "PASS"
    origin_a = first.requirement_observations[0].evidence_origin_id
    assert origin_a.startswith("evidence_")

    fresh = {
        **original,
        "observation_id": _observation_identity(requirement.requirement_id, scope),
        "evidence": "a fresh execution on head B passed",
    }
    second_manager = MagicMock()
    second_manager.get_current_backend_identity.return_value = ("second", "codex", "strong")
    second_manager._last_session_id = "provider-b"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-b"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([fresh], requirement.requirement_id)),
    ):
        second = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-b"}, "base": {"sha": "base-b"}},
            AutomationConfig(),
            backend_manager=second_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    assert second.result == "PASS"
    accepted = second.requirement_observations[0]
    assert (accepted.observed_head_sha, accepted.observed_base_sha, accepted.validation_snapshot) == (
        "head-b",
        "base-b",
        "snapshot-b",
    )
    assert accepted.evidence_origin_id != origin_a
    origin_b = accepted.evidence_origin_id

    carry_forward = {
        **fresh,
        "observation_id": _observation_identity(requirement.requirement_id, scope),
        "evidence_origin_id": origin_b,
        "reuses_prior_evidence": True,
        "carry_forward_basis": "the current diff does not affect publication recovery or its runtime dependencies",
    }

    carry_manager = MagicMock()
    carry_manager.get_current_backend_identity.return_value = ("carry", "codex", "strong")
    carry_manager._last_session_id = "provider-carry"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([carry_forward], requirement.requirement_id)),
    ):
        carried = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=carry_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    assert carried.result == "PASS"
    selected = carried.requirement_observations[0]
    assert selected.evidence_origin_id == origin_b
    assert (selected.observed_head_sha, selected.observed_base_sha, selected.validation_snapshot) == ("head-b", "base-b", "snapshot-b")
    assert selected.assessment_head_sha == "head-c"

    final_manager = MagicMock()
    final_manager.get_current_backend_identity.return_value = ("final", "codex", "strong")
    final_manager._last_session_id = "provider-final"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-d"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([], requirement.requirement_id)) as final_invoke,
    ):
        final = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-d"}, "base": {"sha": "base-d"}},
            AutomationConfig(),
            backend_manager=final_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    prompt = final_invoke.call_args.args[0]
    assert final.result == "PASS"
    assert "execution on head A passed" in prompt
    assert "a fresh execution on head B passed" in prompt
    assert '"observed_head_sha": "head-a"' in prompt
    assert '"observed_head_sha": "head-b"' in prompt
    assert '"observed_base_sha": "base-a"' in prompt
    assert '"observed_base_sha": "base-b"' in prompt
    assert f'"evidence_origin_id": "{origin_a}"' in prompt
    assert f'"evidence_origin_id": "{origin_b}"' in prompt
    assert '"assessment_head_sha": "head-c"' in prompt


def test_stale_checkpoint_cannot_overwrite_independently_accepted_observations(tmp_path) -> None:
    registry = ReviewerSessionRegistry(tmp_path / "reviewers.json")
    newer = RequirementObservation(scope="publication", outcome="ESTABLISHED", evidence="new evidence")
    older = RequirementObservation(scope="reservation", outcome="PARTIAL", evidence="older evidence")
    session = ReviewerSession(repository="owner/repo", pr_number=12, backend_name="codex", backend_type="local", model_name="model")
    # Both checkpoints were prepared before either was accepted and saved.
    registry.save(replace(session, requirement_observations=[newer]))
    registry.save(replace(session, requirement_observations=[older]))
    registry.save(replace(session, requirement_observations=[older]))
    reopened = ReviewerSessionRegistry(registry.path).sessions_for_pr("owner/repo", 12)
    assert reopened[0].requirement_observations == [newer, older]


def test_deferred_ordinary_reviews_preserve_both_accepted_results(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-003", "Persist accepted observations.")
    context = AdversarialValidationContext(
        pr_title="Progress",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3039",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot",
        requirement_manifest_identity="manifest",
    )
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("same", "codex", "model")
    manager._last_session_id = "provider"
    manager.continue_session.return_value = _response([])
    path = tmp_path / "sessions.json"
    pr = {"number": 12, "head": {"sha": "head"}, "base": {"sha": "base"}}

    def observation(scope: str) -> dict[str, str]:
        return {"requirement_id": requirement.requirement_id, "requirement_text": requirement.text, "scope": scope, "outcome": "ESTABLISHED", "evidence": f"evidence for {scope}", "evidence_source": f"test {scope}"}

    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", side_effect=[_response([observation("first")]), _response([observation("second")])]):
        first = run_adversarial_validation("owner/repo", pr, AutomationConfig(), backend_manager=manager, session_registry=ReviewerSessionRegistry(path), defer_session_persistence=True)
        second = run_adversarial_validation("owner/repo", pr, AutomationConfig(), backend_manager=manager, session_registry=ReviewerSessionRegistry(path), defer_session_persistence=True)
        assert first.reviewer_session_checkpoint is not None
        assert second.reviewer_session_checkpoint is not None
        registry = ReviewerSessionRegistry(path)
        registry.save(second.reviewer_session_checkpoint)
        registry.save(first.reviewer_session_checkpoint)
        run_adversarial_validation("owner/repo", pr, AutomationConfig(), backend_manager=manager, session_registry=ReviewerSessionRegistry(path))
    prompts = [call.args[1] for call in manager.continue_session.call_args_list]
    assert any("evidence for first" in prompt and "evidence for second" in prompt for prompt in prompts)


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


def test_merge_retains_same_prose_from_distinct_review_inputs_in_either_order() -> None:
    first = RequirementObservation(
        observation_id="obs_scope",
        requirement_id="#3039/REQ-004",
        requirement_text="Retain earlier evidence as history.",
        scope="publication recovery",
        outcome="ESTABLISHED",
        evidence="restart test passed",
        evidence_source="test_restart",
        observed_head_sha="head",
        observed_base_sha="base-a",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    second = replace(
        first,
        observed_base_sha="base-b",
        validation_snapshot="snapshot-b",
        requirement_manifest_identity="manifest-b",
    )

    assert _merge_requirement_observations([first], [second]) == [first, second]
    assert _merge_requirement_observations([second], [first]) == [second, first]
    assert _merge_requirement_observations([first], [first]) == [first]


def test_ordinary_review_persists_and_projects_observations_after_restart(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-006", "Retain evidence and outstanding questions.")
    context = AdversarialValidationContext(
        pr_title="Retain observations",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3039 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )

    def response(observations: list[dict[str, str]]) -> str:
        return json.dumps(
            {
                "result": "PASS",
                "summary": "scoped review complete",
                "requirement_coverage": [
                    {
                        "requirement_id": requirement.requirement_id,
                        "status": "VERIFIED",
                        "evidence": "The current production path was inspected.",
                    }
                ],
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

    first_observations = [
        {
            "requirement_id": requirement.requirement_id,
            "requirement_text": requirement.text,
            "scope": "unchanged publication boundary",
            "outcome": "ESTABLISHED",
            "evidence": "publication restart passed",
            "evidence_source": "test_publication_restart@head-a",
            "remaining_question": "",
            "limiting_condition": "",
            "carry_forward_basis": "",
        },
        {
            "requirement_id": requirement.requirement_id,
            "requirement_text": requirement.text,
            "scope": "affected reservation boundary",
            "outcome": "PARTIAL",
            "evidence": "reservation write was inspected",
            "evidence_source": "trace-reservation@head-a",
            "remaining_question": "Does offer recovery preserve the reservation?",
            "limiting_condition": "offer projection unavailable",
            "carry_forward_basis": "",
        },
    ]
    state_path = tmp_path / "reviewer-sessions.json"
    first_manager = MagicMock()
    first_manager.get_current_backend_identity.return_value = ("first", "codex", "strong")
    first_manager._last_session_id = "provider-a"
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=response(first_observations)),
    ):
        first = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=first_manager,
            session_registry=ReviewerSessionRegistry(state_path),
        )
    assert first.result == "INCONCLUSIVE"

    second_observations = [
        {
            **first_observations[0],
            "observation_id": _observation_identity(requirement.requirement_id, first_observations[0]["scope"]),
            "scope_description": "recovery in the unchanged publication-to-settlement boundary",
            "scope_anchor": first_observations[0]["scope"],
            "evidence": "the publication restart succeeded",
            "reuses_prior_evidence": True,
            "carry_forward_basis": "the current diff and shared runtime ordering do not affect publication recovery",
        },
        {
            **first_observations[1],
            "observation_id": _observation_identity(requirement.requirement_id, first_observations[1]["scope"]),
            "scope_description": "recovery after reservation but before the offer",
            "scope_anchor": first_observations[1]["scope"],
            "outcome": "VIOLATED",
            "evidence": "offer recovery lost the reservation",
            "evidence_source": "trace-offer@head-b",
            "remaining_question": "",
            "limiting_condition": "",
        },
    ]
    second_context = replace(context, validation_snapshot="snapshot-b")
    second_manager = MagicMock()
    second_manager.get_current_backend_identity.return_value = ("second", "codex", "strong")
    second_manager._last_session_id = "provider-b"
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=second_context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=response(second_observations)) as invoke,
    ):
        second = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-b"}, "base": {"sha": "base-b"}},
            AutomationConfig(),
            backend_manager=second_manager,
            session_registry=ReviewerSessionRegistry(state_path),
        )

    assert second.result == "PASS"
    assert "publication restart passed" in invoke.call_args.args[0]

    # Deliver the older accepted result after the newer contradiction. Exact
    # replay is idempotent, while the independently bound contrary fact remains.
    late_manager = MagicMock()
    late_manager.get_current_backend_identity.return_value = ("late", "codex", "strong")
    late_manager._last_session_id = "provider-late"
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=response(first_observations)),
    ):
        late = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=late_manager,
            session_registry=ReviewerSessionRegistry(state_path),
        )
    assert late.result == "INCONCLUSIVE"

    # A legacy result with no observation array content still receives all
    # retained provenance and uncertainty through a new provider transport.
    final_manager = MagicMock()
    final_manager.get_current_backend_identity.return_value = ("final", "codex", "strong")
    final_manager._last_session_id = "provider-final"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=response([])) as final_invoke,
    ):
        final = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=final_manager,
            session_registry=ReviewerSessionRegistry(state_path),
        )

    prompt = final_invoke.call_args.args[0]
    assert final.result == "PASS"
    assert "publication restart passed" in prompt
    assert "the publication restart succeeded" not in prompt
    assert "test_publication_restart@head-a" in prompt
    assert "Does offer recovery preserve the reservation?" in prompt
    assert "offer recovery lost the reservation" in prompt
    assert "the current diff and shared runtime ordering do not affect publication recovery" in prompt
    assert "recovery after reservation but before the offer" in prompt
    assert _observation_identity(requirement.requirement_id, "affected reservation boundary") in prompt
    assert '"observed_head_sha": "head-a"' in prompt
    assert '"observed_head_sha": "head-b"' in prompt
    assert '"observed_base_sha": "base-a"' in prompt
    assert '"validation_snapshot": "snapshot-a"' in prompt
    assert '"assessment_head_sha": "head-b"' in prompt
    assert '"assessment_validation_snapshot": "snapshot-b"' in prompt
    assert '"assessment_requirement_manifest_identity": "manifest-a"' in prompt


def test_ordinary_review_carries_the_selected_opposing_execution_after_restart(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-004", "Retain the selected historical execution and outcome.")
    context = AdversarialValidationContext(
        pr_title="Select opposing evidence",
        pr_diff="diff --git a/a.py b/a.py\n+change",
        all_changed_files=["a.py"],
        issue_context="Issue #3039",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    scope = "publication recovery"
    established = {
        "requirement_id": requirement.requirement_id,
        "requirement_text": requirement.text,
        "scope": scope,
        "scope_anchor": scope,
        "outcome": "ESTABLISHED",
        "evidence": "one publication trace",
        "evidence_source": "trace/publication",
    }
    path = tmp_path / "sessions.json"
    pr_a = {"number": 3039, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}}

    first_manager = MagicMock()
    first_manager.get_current_backend_identity.return_value = ("first", "codex", "strong")
    first_manager._last_session_id = "provider-a"
    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([established], requirement.requirement_id)):
        first = run_adversarial_validation("owner/repo", pr_a, AutomationConfig(), backend_manager=first_manager, session_registry=ReviewerSessionRegistry(path))
    retained_positive = first.requirement_observations[0]

    violated = {**established, "observation_id": retained_positive.observation_id, "outcome": "VIOLATED"}
    second_manager = MagicMock()
    second_manager.get_current_backend_identity.return_value = ("second", "codex", "strong")
    second_manager._last_session_id = "provider-b"
    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([violated], requirement.requirement_id)):
        second = run_adversarial_validation("owner/repo", pr_a, AutomationConfig(), backend_manager=second_manager, session_registry=ReviewerSessionRegistry(path))
    retained_violation = second.requirement_observations[0]
    assert second.result == "INCONCLUSIVE"
    assert retained_violation.evidence_origin_id != retained_positive.evidence_origin_id

    reuse_violation = {
        **established,
        "observation_id": retained_violation.observation_id,
        "evidence_origin_id": retained_violation.evidence_origin_id,
        "reuses_prior_evidence": True,
        "carry_forward_basis": "current inspection found no implementation, runtime, ordering, or evidence dependency change",
    }
    third_manager = MagicMock()
    third_manager.get_current_backend_identity.return_value = ("third", "codex", "strong")
    third_manager._last_session_id = "provider-c"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-b"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([reuse_violation], requirement.requirement_id)),
    ):
        third = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-b"}, "base": {"sha": "base-b"}},
            AutomationConfig(),
            backend_manager=third_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    carried = third.requirement_observations[0]
    assert carried.evidence_origin_id == retained_violation.evidence_origin_id
    assert carried.outcome == "VIOLATED"
    assert carried.evidence == retained_violation.evidence
    assert carried.observed_head_sha == "head-a"
    assert carried.assessment_head_sha == "head-b"

    reuse_positive = {**reuse_violation, "evidence_origin_id": retained_positive.evidence_origin_id}
    fourth_manager = MagicMock()
    fourth_manager.get_current_backend_identity.return_value = ("fourth", "codex", "strong")
    fourth_manager._last_session_id = "provider-d"
    with (
        patch(
            "auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=replace(context, validation_snapshot="snapshot-c"),
        ),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([reuse_positive], requirement.requirement_id)),
    ):
        fourth = run_adversarial_validation(
            "owner/repo",
            {"number": 3039, "head": {"sha": "head-c"}, "base": {"sha": "base-c"}},
            AutomationConfig(),
            backend_manager=fourth_manager,
            session_registry=ReviewerSessionRegistry(path),
        )
    carried_positive = fourth.requirement_observations[0]
    assert carried_positive.evidence_origin_id == retained_positive.evidence_origin_id
    assert carried_positive.outcome == "ESTABLISHED"
    assert carried_positive.observed_head_sha == "head-a"
    assert carried_positive.assessment_head_sha == "head-c"


def test_inconclusive_ordinary_review_retains_partial_progress_after_restart(tmp_path) -> None:
    requirement = IssueRequirement("#3039/REQ-003", "Persist accepted observations.")
    context = AdversarialValidationContext(
        pr_title="Partial progress",
        pr_diff="diff --git a/a.py b/a.py\n+change",
        all_changed_files=["a.py"],
        issue_context="Issue #3039",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot",
        requirement_manifest_identity="manifest",
    )
    observation = {"requirement_id": requirement.requirement_id, "requirement_text": requirement.text, "scope": "reservation recovery", "outcome": "PARTIAL", "evidence": "reservation persisted", "evidence_source": "trace-a", "remaining_question": "Does offer recover?"}
    response = json.loads(_response([observation]))
    response["result"] = "INCONCLUSIVE"
    response["requirement_coverage"][0]["status"] = "UNVERIFIED"
    response["decision_critical_evidence_gaps"] = [{"requirement_id": requirement.requirement_id, "evidence_needed": "Offer recovery trace", "recovery_attempts": ["Trace unavailable"]}]
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("first", "codex", "model")
    manager._last_session_id = "provider"
    path = tmp_path / "sessions.json"
    pr = {"number": 12, "head": {"sha": "head"}, "base": {"sha": "base"}}
    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(response)):
        result = run_adversarial_validation("owner/repo", pr, AutomationConfig(), backend_manager=manager, session_registry=ReviewerSessionRegistry(path))
    assert result.result == "INCONCLUSIVE"
    next_manager = MagicMock()
    next_manager.get_current_backend_identity.return_value = ("second", "codex", "model")
    next_manager._last_session_id = "other"
    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([])) as invoke:
        run_adversarial_validation("owner/repo", pr, AutomationConfig(), backend_manager=next_manager, session_registry=ReviewerSessionRegistry(path))
    prompt = invoke.call_args.args[0]
    assert "reservation persisted" in prompt
    assert "Does offer recover?" in prompt
    assert '"observed_head_sha": "head"' in prompt


def test_matching_text_and_session_do_not_reauthorize_an_old_manifest(tmp_path):
    requirement = IssueRequirement("#3039/REQ-003", "Persist accepted observations.")
    context = AdversarialValidationContext(pr_title="Revised adoption", pr_diff="diff", issue_context="current", issue_requirements=[requirement], requirement_manifest_mode="explicit-contract", adopted_specification_id="current", validation_snapshot="snapshot", requirement_manifest_identity="new")
    old = RequirementObservation(
        requirement_id=requirement.requirement_id,
        requirement_text=requirement.text,
        observation_id=_observation_identity(requirement.requirement_id, "restart"),
        scope="restart",
        outcome="ESTABLISHED",
        evidence="old execution",
        evidence_source="test_restart",
        evidence_origin_id="evidence_aaaaaaaaaaaaaaaaaaaa",
        requirement_manifest_identity="previous",
    )
    registry = ReviewerSessionRegistry(tmp_path / "sessions.json")
    registry.save(ReviewerSession(repository="owner/repo", pr_number=3039, backend_name="old", backend_type="codex", model_name="strong", adopted_specification_id="current", requirement_observations=[old]))
    claim = {"requirement_id": "REQ-003", "scope": "restart", "outcome": "ESTABLISHED", "evidence": "unchanged", "evidence_source": "test_restart", "reuses_prior_evidence": True, "evidence_origin_id": old.evidence_origin_id, "carry_forward_basis": "No relevant code changes"}
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("new", "codex", "strong")
    manager._last_session_id = "new-session"
    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=_response([claim])) as invoke:
        result = run_adversarial_validation("owner/repo", {"number": 3039, "head": {"sha": "head"}, "base": {"sha": "base"}}, AutomationConfig(), backend_manager=manager, session_registry=registry)
    assert "old execution" not in invoke.call_args.args[0]
    assert result.result == "ERROR"
    assert result.diagnostic_category == "requirement_observation_admission_failed"
    assert registry.get("owner/repo", 3039, "old", "codex", "strong").requirement_observations == [old]
