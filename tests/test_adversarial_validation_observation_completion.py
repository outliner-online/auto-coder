import json
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.adversarial_validator import (
    AdversarialValidationContext,
    IssueRequirement,
    _observation_identity,
    _unfinished_observation_targets,
    _validate_targeted_observation_results,
    run_adversarial_validation,
)
from auto_coder.automation_config import AutomationConfig
from auto_coder.reviewer_session_registry import RequirementObservation, ReviewerSessionRegistry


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
    already_tried.targeted_verification_status = "DEFERRED"
    already_tried.targeted_verification_dispatched = True
    retained = [observation("#3040/REQ-001", "obs_00000000000000000001", evidence="same source evidence")]
    retained[0].targeted_verification_status = "DEFERRED"
    retained[0].targeted_verification_dispatched = True
    complete = observation("#3040/REQ-002", "obs_00000000000000000002", outcome="ESTABLISHED", evidence="passing production-boundary check")
    unexamined = observation("#3040/REQ-003", "obs_00000000000000000003")

    selected = _unfinished_observation_targets([already_tried, complete, unexamined], retained)

    assert [(item.requirement_id, item.observation_id) for item in selected] == [("#3040/REQ-003", "obs_00000000000000000003")]


def test_retained_but_undispatched_ninth_observation_remains_eligible():
    retained = [observation(f"#3040/REQ-{index:03d}", f"obs_{index:020d}") for index in range(1, 10)]
    for entry in retained[:8]:
        entry.targeted_verification_status = "DEFERRED"
        entry.targeted_verification_detail = "first bounded batch did not finish"
        entry.targeted_verification_next_step = "use independent evidence"
        entry.targeted_verification_dispatched = True

    selected = _unfinished_observation_targets([retained[-1]], retained)

    assert selected == [retained[-1]]


def test_ordinary_review_classifies_work_beyond_bounded_batch():
    requirement = IssueRequirement("#3040/REQ-003", "Classify verification work that cannot finish.")
    context = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=3040,
        pr_title="Classify bounded observation work",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3040 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    observations = []
    for index in range(1, 10):
        scope = f"production boundary {index}"
        observations.append(
            {
                "observation_id": _observation_identity(requirement.requirement_id, scope),
                "requirement_id": requirement.requirement_id,
                "requirement_text": requirement.text,
                "scope": scope,
                "scope_anchor": scope,
                "outcome": "UNINSPECTED",
                "remaining_question": f"Does boundary {index} preserve the required behavior?",
            }
        )
    payload = {
        "result": "PASS",
        "summary": "aggregate coverage is complete but observation questions remain",
        "requirement_coverage": [{"requirement_id": requirement.requirement_id, "status": "VERIFIED", "evidence": "aggregate inspection"}],
        "requirement_observations": observations,
        "findings": [],
        "test_oracle_gaps": [],
        "evidence_recovery": [],
        "decision_critical_evidence_gaps": [],
        "specification_gaps": [],
        "unexplained_changes": [],
        "thread_dispositions": [],
    }
    focused_observations = [
        {
            **entry,
            "outcome": "ESTABLISHED",
            "evidence": f"focused evidence for {entry['scope']}",
            "evidence_source": "focused production execution",
            "remaining_question": "",
        }
        for entry in observations[:8]
    ]
    focused = {**payload, "summary": "the bounded batch completed", "requirement_observations": focused_observations}
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("focused", "codex", "strong")
    manager._last_session_id = "session-a"
    manager.continue_session.return_value = json.dumps(focused)
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(payload)),
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=True),
    ):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 3040, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=manager,
        )

    manager.continue_session.assert_called_once()
    remaining = next(entry for entry in result.requirement_observations if entry.scope == "production boundary 9")
    assert remaining.outcome == "UNINSPECTED"
    assert remaining.targeted_verification_status == "DEFERRED"
    assert "batch reached its observation limit" in remaining.targeted_verification_detail
    assert remaining.targeted_verification_next_step == "Include this exact remaining question in the next eligible targeted verification batch."
    assert not remaining.targeted_verification_dispatched


def test_undispatched_deferral_and_changed_question_remain_eligible():
    deferred = observation("#3040/REQ-001", "obs_00000000000000000001", evidence="same source evidence")
    deferred.targeted_verification_status = "DEFERRED"
    deferred.targeted_verification_detail = "session unavailable before dispatch"
    deferred.targeted_verification_next_step = "use the retained reviewer session"

    assert _unfinished_observation_targets([deferred], [deferred]) == [deferred]

    deferred.targeted_verification_dispatched = True
    changed = observation("#3040/REQ-001", deferred.observation_id, evidence="same source evidence")
    changed.remaining_question = "Does the changed obligation preserve state after restart?"
    changed.targeted_verification_next_step = "run the restart-boundary method"

    assert _unfinished_observation_targets([changed], [deferred]) == [changed]


def test_changed_head_gets_current_target_verification_after_prior_attempt(tmp_path):
    requirement = IssueRequirement("#3040/REQ-002", "Verify eligible work on the accepted current target.")

    def context(snapshot: str) -> AdversarialValidationContext:
        return AdversarialValidationContext(
            repo_name="owner/repo",
            pr_number=3040,
            pr_title="Verify changed target",
            pr_diff="diff --git a/a.py b/a.py\n+changed = True",
            all_changed_files=["a.py"],
            issue_context="Issue #3040 requirements",
            issue_requirements=[requirement],
            requirement_manifest_mode="explicit",
            validation_snapshot=snapshot,
            requirement_manifest_identity="manifest-a",
        )

    scope = "production restart boundary"
    observation_payload = {
        "observation_id": _observation_identity(requirement.requirement_id, scope),
        "requirement_id": requirement.requirement_id,
        "requirement_text": requirement.text,
        "scope": scope,
        "scope_anchor": scope,
        "outcome": "UNINSPECTED",
        "evidence": "the same source inspection",
        "evidence_source": "repository inspection",
        "remaining_question": "Does restart preserve the accepted state?",
    }
    payload = {
        "result": "PASS",
        "summary": "the restart question remains open",
        "requirement_coverage": [{"requirement_id": requirement.requirement_id, "status": "VERIFIED", "evidence": "aggregate inspection"}],
        "requirement_observations": [observation_payload],
        "findings": [],
        "test_oracle_gaps": [],
        "evidence_recovery": [],
        "decision_critical_evidence_gaps": [],
        "specification_gaps": [],
        "unexplained_changes": [],
        "thread_dispositions": [],
    }
    empty_focused = {**payload, "summary": "the prior-head attempt had no semantic result", "requirement_observations": []}
    first_manager = MagicMock()
    first_manager.get_current_backend_identity.return_value = ("focused", "codex", "strong")
    first_manager._last_session_id = "session-a"
    first_manager.continue_session.return_value = json.dumps(empty_focused)
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context("snapshot-a")),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(payload)),
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=True),
    ):
        prior = run_adversarial_validation(
            "owner/repo",
            {"number": 3040, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=first_manager,
        )

    prior_observation = prior.requirement_observations[0]
    assert prior_observation.targeted_verification_dispatched
    assert prior_observation.observation_id == observation_payload["observation_id"]
    assert prior_observation.remaining_question == observation_payload["remaining_question"]
    assert prior_observation.evidence == observation_payload["evidence"]
    registry = ReviewerSessionRegistry(tmp_path / "reviewer-sessions.json")
    registry.save(prior.reviewer_session_checkpoint)
    established = {
        **payload,
        "summary": "the current-head restart boundary was verified",
        "requirement_observations": [
            {
                **observation_payload,
                "outcome": "ESTABLISHED",
                "evidence": "current-head restart execution passed",
                "evidence_source": "focused production execution",
                "remaining_question": "",
            }
        ],
    }
    current_manager = MagicMock()
    current_manager.get_current_backend_identity.return_value = ("focused", "codex", "strong")
    current_manager._last_session_id = "session-b"
    current_manager.continue_session.return_value = json.dumps(established)
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context("snapshot-b")),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(payload)),
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=True),
    ):
        current = run_adversarial_validation(
            "owner/repo",
            {"number": 3040, "head": {"sha": "head-b"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=current_manager,
            session_registry=registry,
        )

    current_manager.continue_session.assert_called_once()
    assert current.requirement_observations[0].outcome == "ESTABLISHED"
    assert current.requirement_observations[0].observation_id == prior_observation.observation_id
    assert current.requirement_observations[0].assessment_head_sha == "head-b"
    assert current.requirement_observations[0].assessment_validation_snapshot == "snapshot-b"


def test_targeted_results_are_confined_to_selected_requirement_boundary():
    selected = observation("#3040/REQ-001", "obs_00000000000000000001")
    result = observation("#3040/REQ-001", "obs_00000000000000000001", outcome="ESTABLISHED", evidence="focused execution passed")
    assert _validate_targeted_observation_results([selected], [result]) is None

    other = observation("#3040/REQ-002", "obs_00000000000000000002", outcome="ESTABLISHED", evidence="unselected helper passed")
    assert _validate_targeted_observation_results([selected], [other]) == "targeted result included unselected observation obs_00000000000000000002"

    changed_scope = observation("#3040/REQ-001", "obs_00000000000000000001", outcome="ESTABLISHED", evidence="focused execution passed")
    changed_scope.scope = "a different production boundary"
    assert _validate_targeted_observation_results([selected], [changed_scope]) == "targeted result changed the selected boundary for obs_00000000000000000001"

    assert _validate_targeted_observation_results([selected], [selected]) == "targeted result left unfinished observation obs_00000000000000000001 without a deferred or exhausted disposition"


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


def test_ordinary_review_synthesizes_omitted_requirement_and_cannot_pass(tmp_path):
    requirement = IssueRequirement("#3040/REQ-001", "Observe every authoritative requirement boundary.")
    open_requirement = IssueRequirement("#3040/REQ-005", "Keep unfinished observations non-passing.")
    context = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=3040,
        pr_title="Observe omitted requirements",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3040 requirements",
        issue_requirements=[requirement, open_requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    initial_response = json.dumps(
        {
            "result": "INCONCLUSIVE",
            "summary": "one requirement is unverified and another has unfinished observation work",
            "requirement_coverage": [
                {"requirement_id": requirement.requirement_id, "status": "UNVERIFIED", "evidence": "aggregate inspection did not reach this boundary"},
                {"requirement_id": open_requirement.requirement_id, "status": "VERIFIED", "evidence": "aggregate inspection"},
            ],
            "requirement_observations": [
                {
                    "observation_id": _observation_identity(open_requirement.requirement_id, "production pass boundary"),
                    "requirement_id": open_requirement.requirement_id,
                    "requirement_text": open_requirement.text,
                    "scope": "production pass boundary",
                    "scope_anchor": "production pass boundary",
                    "outcome": "UNINSPECTED",
                    "remaining_question": "Does unfinished work prevent PASS?",
                }
            ],
            "findings": [],
            "test_oracle_gaps": [],
            "evidence_recovery": [],
            "decision_critical_evidence_gaps": [
                {
                    "requirement_id": requirement.requirement_id,
                    "evidence_needed": "Evidence at the omitted authoritative boundary",
                    "recovery_attempts": ["ordinary inspection did not reach it"],
                }
            ],
            "specification_gaps": [],
            "unexplained_changes": [],
            "thread_dispositions": [],
        }
    )
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("focused", "codex", "strong")
    focused_empty = json.dumps(
        {
            "result": "PASS",
            "summary": "focused review returned no semantic observations",
            "requirement_coverage": [
                {"requirement_id": requirement.requirement_id, "status": "VERIFIED", "evidence": "focused transport completed"},
                {"requirement_id": open_requirement.requirement_id, "status": "VERIFIED", "evidence": "focused transport completed"},
            ],
            "requirement_observations": [],
            "findings": [],
            "test_oracle_gaps": [],
            "evidence_recovery": [],
            "decision_critical_evidence_gaps": [],
            "specification_gaps": [],
            "unexplained_changes": [],
            "thread_dispositions": [],
        }
    )
    manager._last_session_id = "session-a"
    manager.continue_session.return_value = focused_empty

    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=initial_response),
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=True),
    ):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 3040, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=manager,
        )

    assert result.result == "INCONCLUSIVE", (result.diagnostic_category, result.diagnostic_reason)
    assert result.requirement_coverage[0].status == "UNVERIFIED"
    assert len(result.requirement_observations) == 2
    outstanding = next(item for item in result.requirement_observations if item.requirement_id == requirement.requirement_id)
    assert outstanding.requirement_id == requirement.requirement_id
    assert outstanding.outcome == "UNINSPECTED"
    assert outstanding.targeted_verification_status == "DEFERRED"
    assert outstanding.targeted_verification_dispatched
    assert "no semantic result" in outstanding.targeted_verification_detail
    assert outstanding.targeted_verification_next_step
    explicit_open = next(item for item in result.requirement_observations if item.requirement_id == open_requirement.requirement_id)
    assert explicit_open.targeted_verification_status == "DEFERRED"
    assert next(item for item in result.requirement_coverage if item.requirement_id == open_requirement.requirement_id).status == "UNVERIFIED"
    manager.continue_session.assert_called_once()
    assert _unfinished_observation_targets(result.requirement_observations, result.reviewer_session_checkpoint.requirement_observations) == []

    registry = ReviewerSessionRegistry(tmp_path / "reviewer-sessions.json")
    registry.save(result.reviewer_session_checkpoint)
    actionable_payload = json.loads(initial_response)
    actionable_payload["result"] = "NEEDS_FIX"
    actionable_payload["summary"] = "A demonstrated violation is ready for correction while observation work remains open."
    actionable_payload["findings"] = [
        {
            "requirement_ids": [open_requirement.requirement_id],
            "finding_identity": "state-loss-on-update",
            "correction_identity": "preserve-state-on-update",
            "violated_requirement": open_requirement.text,
            "evidence_classification": "DEMONSTRATED",
            "reachability": "The public update entry point reaches the destructive branch.",
            "required_behavior": "Preserve accepted state.",
            "actual_behavior": "The update discards accepted state.",
            "evidence": "src/state.py executes the destructive branch.",
            "counterexample": "Given accepted state, the update discards it.",
            "anchor_path": "src/state.py",
        }
    ]
    actionable_manager = MagicMock()
    actionable_manager.get_current_backend_identity.return_value = ("focused", "codex", "strong")
    actionable_manager._last_session_id = "session-actionable"
    actionable_manager.has_retained_local_session.return_value = True
    actionable_manager.continue_session.return_value = json.dumps(actionable_payload)
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(actionable_payload)),
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=True),
    ):
        actionable = run_adversarial_validation(
            "owner/repo",
            {"number": 3040, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=actionable_manager,
            session_registry=registry,
        )

    assert actionable.result == "NEEDS_FIX"
    assert [finding.finding_identity for finding in actionable.findings] == ["state-loss-on-update"]
    # The one continuation is the ordinary incremental review. A second call
    # here would delay its actionable finding on unrelated focused work.
    actionable_manager.continue_session.assert_called_once()

    focused_observations = []
    for entry in result.requirement_observations:
        focused_observations.append(
            {
                "observation_id": entry.observation_id,
                "requirement_id": entry.requirement_id,
                "requirement_text": entry.requirement_text,
                "scope": entry.scope,
                "scope_anchor": entry.scope_anchor,
                "outcome": "ESTABLISHED",
                "evidence": f"focused evidence for {entry.requirement_id}",
                "evidence_source": "focused production execution",
                "remaining_question": "",
            }
        )
    focused_response = json.dumps(
        {
            **json.loads(focused_empty),
            "summary": "the deferred observations were examined on continuation",
            "requirement_observations": focused_observations,
        }
    )
    revised = json.loads(initial_response)
    revised["requirement_coverage"][0]["evidence"] = "New restart trace available."
    revised["requirement_observations"][0]["evidence"] = "New handoff trace available."
    continued_manager = MagicMock()
    continued_manager.get_current_backend_identity.return_value = ("focused", "codex", "strong")
    continued_manager._last_session_id = "session-b"
    continued_manager.has_retained_local_session.side_effect = lambda session_id: session_id == "session-b"
    continued_manager.continue_session.return_value = focused_response
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(revised)),
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=True),
    ):
        continued = run_adversarial_validation(
            "owner/repo",
            {"number": 3040, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=continued_manager,
            session_registry=registry,
        )

    continued_manager.continue_session.assert_called_once()
    assert continued.result == "PASS"
    assert not continued.decision_critical_evidence_gaps
    assert {entry.outcome for entry in continued.requirement_observations} == {"ESTABLISHED"}
    assert all(entry.targeted_verification_dispatched for entry in continued.requirement_observations)


@pytest.mark.parametrize("focused_outcome", [None, "ESTABLISHED", "VIOLATED"])
def test_explicit_open_observation_controls_pass_after_focused_result(focused_outcome):
    requirement = IssueRequirement("#3040/REQ-005", "Keep unfinished observations non-passing.")
    context = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=3040,
        pr_title="Keep open observations non-passing",
        pr_diff="diff --git a/a.py b/a.py\n+changed = True",
        all_changed_files=["a.py"],
        issue_context="Issue #3040 requirements",
        issue_requirements=[requirement],
        requirement_manifest_mode="explicit",
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="manifest-a",
    )
    payload = {
        "result": "PASS",
        "summary": "whole-requirement coverage claimed complete",
        "requirement_coverage": [{"requirement_id": requirement.requirement_id, "status": "VERIFIED", "evidence": "aggregate inspection"}],
        "requirement_observations": [
            {
                "observation_id": _observation_identity(requirement.requirement_id, "production pass boundary"),
                "requirement_id": "REQ-005",
                "scope": "production pass boundary",
                "scope_anchor": "production pass boundary",
                "outcome": "PARTIAL",
                "evidence": "publication recovery already passed",
                "evidence_source": "existing production execution",
                "remaining_question": "Does unfinished work prevent PASS?",
            }
        ],
        "findings": [],
        "test_oracle_gaps": [],
        "evidence_recovery": [],
        "decision_critical_evidence_gaps": [],
        "specification_gaps": [],
        "unexplained_changes": [],
        "thread_dispositions": [],
    }
    focused_observations = []
    if focused_outcome:
        focused_observations = [
            {
                "observation_id": payload["requirement_observations"][0]["observation_id"],
                "requirement_id": "REQ-005",
                "requirement_text": "Synthetic misquote",
                "outcome": focused_outcome,
                "evidence": "production pass boundary completed successfully",
                "evidence_source": "focused production execution",
                "remaining_question": "",
            }
        ]
    focused = {**payload, "summary": "focused transport completed", "requirement_observations": focused_observations}
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("focused", "codex", "strong")
    manager._last_session_id = "session-a"
    manager.continue_session.return_value = json.dumps(focused)
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(payload)),
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=True),
    ):
        result = run_adversarial_validation(
            "owner/repo",
            {"number": 3040, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}},
            AutomationConfig(),
            backend_manager=manager,
        )

    expected_result = "ERROR" if focused_outcome == "VIOLATED" else "PASS" if focused_outcome == "ESTABLISHED" else "INCONCLUSIVE"
    expected_coverage = "VIOLATED" if focused_outcome == "VIOLATED" else "VERIFIED" if focused_outcome == "ESTABLISHED" else "UNVERIFIED"
    assert result.result == expected_result
    assert result.requirement_coverage[0].status == expected_coverage
    assert len(result.requirement_observations) == 1
    assert result.requirement_observations[0].requirement_text == requirement.text
    assert result.requirement_observations[0].scope == "production pass boundary"
    if focused_outcome:
        assert result.requirement_observations[0].outcome == focused_outcome
        assert result.requirement_observations[0].targeted_verification_dispatched
        assert "publication recovery already passed" in result.requirement_observations[0].evidence
        assert "production pass boundary completed successfully" in result.requirement_observations[0].evidence
        assert result.requirement_observations[0].evidence_source == "existing production execution; focused production execution"
        if focused_outcome == "VIOLATED":
            assert result.findings == []
            assert result.diagnostic_category == "violated_requirement_without_finding"
    else:
        assert result.requirement_observations[0].targeted_verification_status == "DEFERRED"
        assert "no semantic result" in result.requirement_observations[0].targeted_verification_detail
    manager.continue_session.assert_called_once()


@pytest.mark.parametrize(
    "case",
    [
        "timeout",
        "unavailable",
        "changed",
        "foreign",
        "duplicate",
        "exhausted",
        "partial",
        "file_gap",
        "conflict",
        "deferred",
        *[f"{level}:{key}" for level in ("response", "observation") for key in ("head_sha", "base_sha", "validation_snapshot", "requirement_manifest_identity")],
    ],
)
def test_initial_hold_keeps_unresolved_evidence_and_rejects_stale_answers(tmp_path, case):
    requirement = IssueRequirement("#3238/REQ-001", "Persist and restore accepted findings.")
    context = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=3238,
        pr_title="Restore findings",
        pr_diff="diff --git a/state.py b/state.py\n+restore()",
        all_changed_files=["state.py"],
        unverified_files=["state.py"] if case == "file_gap" else [],
        issue_context=requirement.text,
        issue_requirements=[requirement],
        validation_snapshot="snapshot-a",
        requirement_manifest_identity="" if case == "deferred" else "manifest-a",
    )
    rid = requirement.requirement_id
    saved = dict(requirement_id=rid, requirement_text=requirement.text, scope="save", outcome="ESTABLISHED", evidence="Save passed.", evidence_source="test_save")
    pending = dict(saved, scope="restore", outcome="PARTIAL", evidence="Read verified.", evidence_source="test_read", remaining_question="Is state restored?")
    if case == "exhausted":
        pending.update(targeted_verification_status="EXHAUSTED", targeted_verification_detail="No runtime available.")
    initial = dict(
        result="INCONCLUSIVE",
        summary="Restore is open.",
        requirement_coverage=[dict(requirement_id=rid, status="UNVERIFIED", evidence="Save passed.")],
        decision_critical_evidence_gaps=[dict(requirement_id=rid, evidence_needed="Is state restored?", recovery_attempts=["Inspected read."])],
        requirement_observations=[saved, pending],
        findings=[],
    )
    answer = dict(pending, outcome="ESTABLISHED", remaining_question="", evidence="Restore passed.", evidence_source="test_restore")
    if case == "foreign":
        answer["assessment_base_sha"] = "other-base"
    if case == "partial":
        answer.update(outcome="PARTIAL", remaining_question="Is restore atomic?", evidence="Restore started.", targeted_verification_status="EXHAUSTED", targeted_verification_detail="Runtime limit reached.")
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("reviewer", "codex", "model")
    manager._last_session_id = None if case == "unavailable" else "session"
    manager.has_retained_local_session.return_value = True
    focused = dict(result="PASS", summary="Focused", requirement_observations=[answer] * (2 if case == "duplicate" else 1), findings=[])
    if case == "conflict":
        focused.update(requirement_coverage=initial["requirement_coverage"], decision_critical_evidence_gaps=initial["decision_critical_evidence_gaps"])
    if ":" in case:
        level, key = case.split(":")
        current = {"head_sha": "head-a", "base_sha": "base-a", "validation_snapshot": "snapshot-a", "requirement_manifest_identity": "manifest-a"}[key]
        if level == "observation":
            key = "assessment_" + key
        target = focused if level == "response" else answer
        target[key] = current
        # Preserve both keys on the wire, with the stale value first.
        raw = json.dumps(focused).replace(f'"{key}":', f'"{key}": "stale", "{key}":', 1)
        assert raw.count(f'"{key}":') == 2
        manager.continue_session.return_value = raw
    else:
        manager.continue_session.return_value = json.dumps(focused)
    if case == "timeout":
        manager.continue_session.side_effect = TimeoutError("verification timed out")
    registry = ReviewerSessionRegistry(tmp_path / "sessions.json")
    pr = {"number": 3238, "head": {"sha": "head-a"}, "base": {"sha": "base-a"}}
    with (
        patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context),
        patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(initial)) as ordinary,
        patch("auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=case != "changed"),
    ):
        result = run_adversarial_validation("owner/repo", pr, AutomationConfig(), backend_manager=manager, session_registry=registry)
        ordinary.assert_called_once()
        if case == "deferred":
            manager.continue_session.assert_not_called()
            registry.save(result.reviewer_session_checkpoint)
            manager.continue_session.side_effect = [json.dumps(initial), json.dumps(focused)]
            continued = run_adversarial_validation("owner/repo", pr, AutomationConfig(), backend_manager=manager, session_registry=registry)
            assert manager.continue_session.call_count == 2
            assert continued.result == "INCONCLUSIVE"
            assert {item.scope: item.outcome for item in continued.requirement_observations} == {"save": "ESTABLISHED", "restore": "ESTABLISHED"}
            return
        if case == "timeout":
            registry.save(result.reviewer_session_checkpoint)
            manager.continue_session.side_effect = None
            manager.continue_session.return_value = json.dumps(initial)
            repeated = run_adversarial_validation("owner/repo", pr, AutomationConfig(), backend_manager=manager, session_registry=registry)
            assert repeated.result == "INCONCLUSIVE"
    assert manager.continue_session.call_count == (0 if case in {"unavailable", "exhausted"} else 2 if case == "timeout" else 1)
    assert not result.is_pass and not result.findings
    facts = {item.scope: item for item in result.requirement_observations}
    assert facts["save"].outcome == "ESTABLISHED" and facts["save"].evidence == "Save passed."
    assert "Read verified." in facts["restore"].evidence
    if case == "conflict":
        assert result.result == "INCONCLUSIVE"
        assert result.requirement_coverage[0].status == "UNVERIFIED"
        assert result.decision_critical_evidence_gaps[0].requirement_id == rid
        assert "Restore passed." in facts["restore"].evidence
    elif case == "file_gap":
        assert result.diagnostic_category == "pass_with_unresolved_changed_file_evidence"
    else:
        assert result.result == "INCONCLUSIVE"
        assert result.requirement_coverage[0].status == "UNVERIFIED"
        assert facts["restore"].outcome == "PARTIAL"
        assert facts["restore"].targeted_verification_detail
        assert "Restore passed." not in facts["restore"].evidence


@pytest.mark.parametrize("key,expected", [("REQ-003", "ERROR"), ("#5/REQ-003", "PASS"), ("#6/REQ-003", "PASS"), ("#7/REQ-003", "ERROR")])
def test_observation_owner_is_resolved_in_full_manifest(tmp_path, key, expected):
    requirements = [IssueRequirement("#5/REQ-003", "First obligation"), IssueRequirement("#6/REQ-003", "Second obligation")]
    context = AdversarialValidationContext(
        repo_name="owner/repo", pr_number=3040, pr_title="collision", pr_diff="diff", issue_context="linked issues", issue_requirements=requirements, requirement_manifest_mode="explicit-contract", validation_snapshot="snapshot", requirement_manifest_identity="manifest"
    )
    payload = {
        "result": "PASS",
        "summary": "checked",
        "findings": [],
        "requirement_coverage": [{"requirement_id": req.requirement_id, "status": "VERIFIED", "evidence": "checked sample.py"} for req in requirements],
        "requirement_observations": [{"requirement_id": key, "requirement_text": "First obligation", "scope": "restart", "outcome": "ESTABLISHED", "evidence": "durable state restored", "evidence_source": "test_restart"}],
    }
    manager = MagicMock()
    manager.get_current_backend_identity.return_value = ("reviewer", "codex", "strong")
    manager._last_session_id = "session"
    registry = ReviewerSessionRegistry(tmp_path / "registry.json")
    with patch("auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=context), patch("auto_coder.adversarial_validator.run_llm_prompt", return_value=json.dumps(payload)):
        result = run_adversarial_validation("owner/repo", {"number": 3040, "head": {"sha": "head"}, "base": {"sha": "base"}}, AutomationConfig(), backend_manager=manager, session_registry=registry)
    assert result.result == expected
    saved = ReviewerSessionRegistry(registry.path).sessions_for_pr("owner/repo", 3040)
    rows = [item for session in saved for item in session.requirement_observations]
    if expected == "ERROR":
        assert rows == []
    else:
        assert len(rows) == 1
        assert (rows[0].requirement_id, rows[0].requirement_text, rows[0].observation_id) == (key, "First obligation" if key.startswith("#5/") else "Second obligation", _observation_identity(key, "restart"))
