import json
from dataclasses import replace
from pathlib import Path

import pytest

from auto_coder.invocation_admission import bind_pr_review_designation
from auto_coder.pr_review_cycle import ContractSnapshot, Finding, StrongPolicyIdentity
from auto_coder.pr_review_execution import ReviewExecutionInput, ReviewMode, ScopeAssessment, _review_correction_basis, build_review_prompt, parse_review_result


def _input(mode: ReviewMode = ReviewMode.STRONG_AUDIT) -> ReviewExecutionInput:
    finding = Finding(
        finding_id="finding-a",
        origin_round_id="round-a",
        requirement_ids=("#2101/REQ-007",),
        requirement_texts=("Verify every outstanding finding.",),
        counterexample="The second supported path remains unprotected.",
        expected_behavior="Both supported paths preserve the invariant.",
        actual_behavior="One path loses the state.",
        evidence="src/state.py:40 reaches delete_two.",
        affected_boundary="delete_two",
        material_consequence="Persisted state is lost.",
        focused_regression_scenario="Exercise both deletion paths.",
    )
    return ReviewExecutionInput(
        mode=mode,
        round_id="round-a",
        attempt_id="attempt-1",
        head_sha="a" * 40,
        base_sha="b" * 40,
        contract=ContractSnapshot(("#2101",), "REQ-007: Verify every outstanding finding."),
        policy=StrongPolicyIdentity("strong-route", '{"model":"strong"}', "v1"),
        repository_evidence="current source and tests",
        diff_evidence="complete cumulative diff",
        finding_set_revision=3 if mode is ReviewMode.ORDINARY_CLOSURE else 0,
        findings=(finding,) if mode is ReviewMode.ORDINARY_CLOSURE else (),
        audited_head_sha="c" * 40,
    )


def _identity(expected: ReviewExecutionInput) -> dict:
    return {
        "round_id": expected.round_id,
        "attempt_id": expected.attempt_id,
        "head_sha": expected.head_sha,
        "base_sha": expected.base_sha,
        "contract_identity": expected.contract.identity,
        "policy_identity": expected.policy.identity,
        "finding_set_revision": expected.finding_set_revision,
    }


def test_strong_prompt_is_independent_and_role_tagged() -> None:
    prompt = build_review_prompt(_input())
    assert "never add requirements or narrow compliant choices" in prompt
    assert "explicitly present a separate specification-change proposal" in prompt
    assert "Preserve required conflict findings against existing guarantees" in prompt
    assert "STRONG_AUDIT" in prompt
    assert "current source and tests" in prompt
    assert "Accepted portable findings (empty for independent STRONG_AUDIT):\n[]" in prompt
    assert "continue a prior conversation" in prompt
    assert "Do not execute test wrappers, formatters, builds, setup scripts" in prompt
    assert "Inspect source/tests and supplied CI evidence" in prompt


@pytest.mark.parametrize("mode", list(ReviewMode))
def test_editable_review_prompt_preserves_scope_and_independent_approval(mode: ReviewMode) -> None:
    with bind_pr_review_designation():
        prompt = build_review_prompt(_input(mode))
    for rule in (
        "write and run verification code",
        "discards experimental edits",
        "Deliver findings and evidence to the implementer",
        "A passing check after an experimental fix cannot approve that commit",
        "Do not run the full repository suite",
        "stage, commit, push, merge, or mutate GitHub",
        "Do not continue a prior conversation",
    ):
        assert rule in prompt
    assert "strictly read-only" not in prompt
    assert "Do not execute test wrappers" not in prompt
    assert "$review_permissions" not in prompt
    assert ("inconclusive_reason" in prompt) == (mode is ReviewMode.STRONG_AUDIT)


@pytest.mark.parametrize("mode", list(ReviewMode))
def test_prompt_identity_instructions_produce_parseable_response(mode: ReviewMode) -> None:
    expected = _input(mode)
    prompt = build_review_prompt(expected)
    identity_block = prompt.split("Identity (copy every value exactly into the JSON response):\n", 1)[1].split("Issue identities:", 1)[0]
    payload = {}
    for line in identity_block.splitlines():
        key, separator, value = line.strip().partition("=")
        if separator:
            payload[key] = int(value) if key == "finding_set_revision" else value
    assert set(payload) == set(_identity(expected))
    payload.update(result="PASS", findings=[], inconclusive_reason="OTHER")
    if mode is ReviewMode.ORDINARY_CLOSURE:
        payload.update(
            dispositions=[{"finding_id": "finding-a", "status": "FIXED", "evidence": "Both production paths preserve state."}],
            scope="BOUNDED",
            scope_evidence="Only the guard and its regression changed.",
        )
    result = parse_review_result(json.dumps(payload), expected, "reviewer/model")
    assert result.diagnostic == ""
    assert result.verdict == "PASS"
    assert result.mode is mode
    assert result.inconclusive_reason == ""


@pytest.mark.parametrize("reported_mode", [None, "STRONG_AUDIT", "ORDINARY_CLOSURE", "unknown"])
def test_response_mode_cannot_bypass_closure_requirements(reported_mode: str | None) -> None:
    expected = _input(ReviewMode.ORDINARY_CLOSURE)
    payload = {**_identity(expected), "result": "PASS", "findings": []}
    if reported_mode is not None:
        payload["mode"] = reported_mode
    result = parse_review_result(json.dumps(payload), expected, "reviewer/model")
    assert result.diagnostic == "Every accepted finding requires exactly one disposition"
    assert not result.is_complete
    assert result.mode is ReviewMode.ORDINARY_CLOSURE


def test_response_mode_cannot_change_strong_result_role() -> None:
    expected = _input()
    payload = {**_identity(expected), "mode": "ORDINARY_CLOSURE", "result": "PASS", "findings": []}
    result = parse_review_result(json.dumps(payload), expected, "reviewer/model")
    assert result.is_complete
    assert result.mode is ReviewMode.STRONG_AUDIT
    assert not result.grants_closure_evidence


@pytest.mark.parametrize("regression_gap", [False, True])
def test_prompt_finding_schema_is_accepted_without_key_or_type_translation(regression_gap: bool) -> None:
    expected = _input()
    prompt = build_review_prompt(expected)
    finding = json.loads(prompt.split("```json\n", 1)[1].split("```", 1)[0])
    assert "requirement_texts" not in finding
    finding["requirement_ids"] = ["#2101/REQ-007"]
    finding["is_regression_gap"] = regression_gap
    if regression_gap:
        finding["plausible_incorrect_implementation"] = "Only one deletion path checks the guard."
        finding["why_tests_admit_it"] = "The test exercises only the guarded path."
    payload = {**_identity(expected), "result": "FINDINGS", "findings": [finding]}
    result = parse_review_result(json.dumps(payload), expected, "reviewer/model")
    assert result.diagnostic == ""
    assert result.verdict == "FINDINGS"
    assert len(result.findings) == 1
    assert result.findings[0].finding_id == "stable-finding-id"
    assert result.findings[0].evidence == "Source locations and concrete behavioral evidence."
    assert result.findings[0].is_regression_gap is regression_gap


def test_strong_parser_preserves_portable_finding_fields() -> None:
    expected = _input()
    payload = {
        **_identity(expected),
        "result": "FINDINGS",
        "findings": [
            {
                "finding_id": "stable-a",
                "requirement_ids": ["#2101/REQ-007"],
                "requirement_texts": ["Verify every outstanding finding."],
                "counterexample": "Given both paths, the second remains broken.",
                "expected_behavior": "Both paths preserve state.",
                "actual_behavior": "The second loses state.",
                "evidence": "src/state.py:40",
                "affected_boundary": "delete_two",
                "is_regression_gap": True,
                "plausible_incorrect_implementation": "Guard only delete_one.",
                "why_tests_admit_it": "Tests exercise delete_one only.",
                "material_consequence": "Persisted state is lost.",
                "focused_regression_scenario": "Exercise delete_two.",
            }
        ],
    }
    result = parse_review_result(json.dumps(payload), expected, "strong/codex/model")
    assert result.is_complete
    assert result.findings[0].finding_id == "stable-a"
    assert result.findings[0].why_tests_admit_it == "Tests exercise delete_one only."
    assert result.reviewer_provenance == "strong/codex/model"


def test_closure_rejects_missing_disposition_and_identity_mismatch() -> None:
    expected = _input(ReviewMode.ORDINARY_CLOSURE)
    missing = {**_identity(expected), "result": "PASS", "findings": [], "dispositions": [], "scope": "BOUNDED", "scope_evidence": "Only the guard and regression changed."}
    assert "Every accepted finding" in parse_review_result(json.dumps(missing), expected, "ordinary/model").diagnostic
    missing["head_sha"] = "d" * 40
    assert parse_review_result(json.dumps(missing), expected, "ordinary/model").diagnostic == "Mismatched or missing head_sha"


def test_closure_pass_requires_fixed_or_invalid_and_bounded_scope() -> None:
    expected = _input(ReviewMode.ORDINARY_CLOSURE)
    payload = {
        **_identity(expected),
        "result": "PASS",
        "findings": [],
        "dispositions": [{"finding_id": "finding-a", "status": "FIXED", "evidence": "Both production paths now enforce the invariant."}],
        "scope": "BOUNDED",
        "scope_evidence": "The full audited-head-to-current-head diff contains only the two-path guard and its regression.",
    }
    result = parse_review_result(json.dumps(payload), expected, "ordinary/codex/model")
    assert result.grants_closure_evidence
    assert result.scope is ScopeAssessment.BOUNDED
    assert result.dispositions[0].status == "FIXED"


def test_closure_unknown_scope_preserves_convergence_without_granting_closure() -> None:
    expected = _input(ReviewMode.ORDINARY_CLOSURE)
    payload = {
        **_identity(expected),
        "result": "PASS",
        "findings": [],
        "dispositions": [{"finding_id": "finding-a", "status": "FIXED", "evidence": "The named path is corrected."}],
        "scope": "UNKNOWN",
        "scope_evidence": "Source evidence exists but semantic impact is unclear.",
    }
    result = parse_review_result(json.dumps(payload), expected, "ordinary/codex/model")
    assert result.is_complete
    assert not result.grants_closure_evidence
    assert result.scope is ScopeAssessment.UNKNOWN
    assert result.scope_evidence == "Source evidence exists but semantic impact is unclear."


def test_closure_expanded_scope_preserves_convergence_for_renewed_audit() -> None:
    expected = _input(ReviewMode.ORDINARY_CLOSURE)
    payload = {
        **_identity(expected),
        "result": "PASS",
        "findings": [],
        "dispositions": [{"finding_id": "finding-a", "status": "INVALID", "evidence": "The cited path is unreachable under REQ-007."}],
        "scope": "EXPANDED",
        "scope_evidence": "The cumulative diff also introduces independent durable coordination.",
    }
    result = parse_review_result(json.dumps(payload), expected, "ordinary/codex/model")
    assert result.is_complete
    assert not result.grants_closure_evidence
    assert result.verdict == "PASS"
    assert result.scope is ScopeAssessment.EXPANDED


def test_obsolete_verdict_key_is_rejected() -> None:
    expected = _input()
    result = parse_review_result(json.dumps({**_identity(expected), "verdict": "PASS", "findings": []}), expected, "reviewer/model")
    assert result.diagnostic == "Invalid result"
    assert not result.is_complete


def test_strong_prompt_cannot_be_embedded_as_ordinary_closure() -> None:
    with pytest.raises(ValueError):
        build_review_prompt(_input(), embedded_closure=True)


def _correction_payload(expected: ReviewExecutionInput) -> dict:
    return {
        **_identity(expected),
        "result": "FINDINGS",
        "findings": [
            {
                "finding_id": "input-head-defect",
                "requirement_ids": ["#2101/REQ-007"],
                "requirement_texts": ["Verify every outstanding finding."],
                "counterexample": "The second supported deletion path loses persisted state.",
                "expected_behavior": "Both deletion paths preserve persisted state.",
                "actual_behavior": "The admitted input head guards only delete_one.",
                "evidence": "src/state.py:40 invokes delete_two without the required guard.",
                "affected_boundary": "src/state.py:delete_two",
                "focused_regression_scenario": "Exercise delete_two with persisted state and assert it is retained.",
            }
        ],
    }


@pytest.mark.parametrize("regression_gap", [False, True])
@pytest.mark.parametrize("declaration", [False, True])
def test_strong_correction_retains_complete_current_requirement_evidence(regression_gap, declaration):
    expected = replace(_input(), contract=ContractSnapshot(("#2101",), "Issue #2101 REQ-007: Verify every outstanding finding."))
    payload = _correction_payload(expected)
    if declaration:
        payload["findings"][0]["requirement_texts"] = ["REQ-007: Verify every outstanding finding."]
    if regression_gap:
        payload["findings"][0].update(
            is_regression_gap=True,
            plausible_incorrect_implementation="Remove the guard on delete_two.",
            why_tests_admit_it="All existing regressions invoke delete_one.",
            material_consequence="Persisted state is lost through the second supported entry point.",
        )
    result = parse_review_result(json.dumps(payload), expected, "strong/model")

    basis, refusal = _review_correction_basis(expected, result)

    assert refusal == ""
    assert basis is not None
    assert basis.head_sha == expected.head_sha
    assert basis.contract_identity == expected.contract.identity
    assert basis.verdict == "FINDINGS"
    blocker = basis.blockers[0]
    assert blocker.requirement_ids == ("#2101/REQ-007",)
    assert blocker.requirement_texts == ("Verify every outstanding finding.",)
    assert result.findings[0].requirement_texts == blocker.requirement_texts
    assert blocker.actual_behavior == payload["findings"][0]["actual_behavior"]
    assert blocker.kind == ("TEST_ORACLE" if regression_gap else "IMPLEMENTATION")
    if regression_gap:
        assert payload["findings"][0]["why_tests_admit_it"] in blocker.evidence
        assert payload["findings"][0]["material_consequence"] in blocker.evidence


@pytest.mark.parametrize("invalid", ["pass", "inconclusive", "malformed", "stale_head", "unknown_requirement", "unrelated_issue_same_text", "duplicate_requirement", "missing_counterexample", "optional_test", "invalid_gap_type"])
def test_strong_correction_requires_pre_edit_finding_bound_to_current_contract(invalid):
    expected = _input()
    payload = _correction_payload(expected)
    if invalid in {"pass", "inconclusive"}:
        payload.update(result=invalid.upper(), findings=[])
    elif invalid == "stale_head":
        payload["head_sha"] = "d" * 40
    elif invalid == "unknown_requirement":
        payload["findings"][0]["requirement_ids"] = ["#2101/REQ-999"]
    elif invalid == "unrelated_issue_same_text":
        expected = replace(expected, repository_evidence="Parent Issue #99 declares REQ-007: Verify every outstanding finding.")
        payload["findings"][0]["requirement_ids"] = ["#99/REQ-007"]
        payload["findings"][0]["requirement_texts"] = ["REQ-007: Verify every outstanding finding."]
    elif invalid == "duplicate_requirement":
        payload["findings"][0]["requirement_ids"] *= 2
        payload["findings"][0]["requirement_texts"] *= 2
    elif invalid == "missing_counterexample":
        payload["findings"][0]["counterexample"] = ""
    elif invalid == "invalid_gap_type":
        payload["findings"][0]["is_regression_gap"] = []
    elif invalid == "optional_test":
        payload["findings"][0]["is_regression_gap"] = True
        payload["findings"][0]["material_consequence"] = ""
    response = "locally fixed, all tests now pass" if invalid == "malformed" else json.dumps(payload)

    basis, refusal = _review_correction_basis(expected, parse_review_result(response, expected, "strong/model"))

    assert basis is None
    assert refusal


def test_captured_strong_declaration_retains_canonical_correction_basis():
    """Replay the portable final response refused by PR #2944's Strong audit."""
    capture = json.loads((Path(__file__).parent / "data" / "pr2944_strong_requirement_declaration.json").read_text())
    payload = capture["response"]
    expected = ReviewExecutionInput(
        mode=ReviewMode.STRONG_AUDIT,
        round_id=payload["round_id"],
        attempt_id=payload["attempt_id"],
        head_sha=payload["head_sha"],
        base_sha=payload["base_sha"],
        contract=ContractSnapshot(tuple(capture["contract"]["issue_ids"]), capture["contract"]["requirements_text"]),
        policy=StrongPolicyIdentity(**capture["policy"]),
        repository_evidence="Captured target PR #2944 at its admitted input revision.",
        diff_evidence="The response's finding remains about the admitted input HEAD.",
        repository=payload["repository"],
        pr_number=payload["pr_number"],
        open_epoch=payload["open_epoch"],
        attempt_sequence=payload["attempt_sequence"],
        finding_set_revision=payload["finding_set_revision"],
        audited_head_sha=payload["audited_head_sha"],
    )
    result = parse_review_result(json.dumps(payload), expected, "codex/gpt-6.1-terra")
    truncated = dict(payload, contract_identity=payload["contract_identity"][:-1])
    assert parse_review_result(json.dumps(truncated), expected, "codex/gpt-6.1-terra").diagnostic == "Mismatched or missing contract_identity"
    current = expected.bind_contract_echo(expected.contract.identity)
    assert "contract_identity=S1\n" in build_review_prompt(current)
    replay = parse_review_result(json.dumps(dict(payload, contract_identity="S1")), current, "codex/gpt-6.1-terra")
    assert replay == result
    assert _review_correction_basis(current, replay) == _review_correction_basis(expected, result)

    basis, refusal = _review_correction_basis(expected, result)

    assert result.is_complete, result.diagnostic
    assert refusal == ""
    assert basis is not None
    assert basis.head_sha == payload["head_sha"]
    assert basis.contract_identity == payload["contract_identity"]
    assert basis.verdict == "FINDINGS"
    (blocker,) = basis.blockers
    assert blocker.kind == "TEST_ORACLE"
    assert blocker.requirement_ids == ("#2894/REQ-006",)
    assert blocker.requirement_texts == (capture["expected_requirement_body"],)
    assert result.findings[0].requirement_texts == blocker.requirement_texts


@pytest.mark.parametrize("mode", list(ReviewMode))
@pytest.mark.parametrize("echo", [None, "REQ-008: Arbitrary prose"])
def test_review_findings_use_snapshot_body(mode, echo):
    expected = _input(mode)
    payload = _correction_payload(expected)
    if mode is ReviewMode.ORDINARY_CLOSURE:
        payload.update(dispositions=[{"finding_id": "finding-a", "status": "OPEN", "evidence": "delete_two remains unguarded"}], scope="BOUNDED", scope_evidence="current diff inspected")
    finding = payload["findings"][0]
    finding["requirement_ids"] = ["REQ-007"]
    finding.pop("requirement_texts")
    if echo:
        finding["requirement_texts"] = [echo]
    result = parse_review_result(json.dumps(payload), expected, "reviewer")
    assert result.verdict == "FINDINGS", result.diagnostic
    assert result.findings[0].requirement_ids == ("#2101/REQ-007",)
    assert result.findings[0].requirement_texts == ("Verify every outstanding finding.",)


def test_strong_collision_requires_qualified_id_and_preserves_trusted_text_check():
    expected = replace(_input(), contract=ContractSnapshot(("#1", "#2"), "Issue #1 REQ-007: First.\nIssue #2 REQ-007: Second."))
    payload = _correction_payload(expected)
    row = payload["findings"][0]
    row.pop("requirement_texts")
    row["requirement_ids"] = ["REQ-007"]
    assert not parse_review_result(json.dumps(payload), expected, "reviewer").is_complete
    row["requirement_ids"] = ["#2/REQ-007"]
    result = parse_review_result(json.dumps(payload), expected, "reviewer")
    assert result.findings[0].requirement_texts == ("Second.",)
    tampered = replace(result, findings=(replace(result.findings[0], requirement_texts=("First.",)),))
    assert _review_correction_basis(expected, tampered) == (None, "The Strong report does not match a current explicit Requirement")


def test_strong_audit_blocked_verification_cannot_grant_closure():
    expected = _input()
    payload = {**_identity(expected), "result": "INCONCLUSIVE", "findings": []}
    result = parse_review_result(json.dumps(payload), expected, "reviewer/model")
    assert result.diagnostic == ""
    assert result.verdict == "INCONCLUSIVE"
    assert result.inconclusive_reason == "UNSPECIFIED"
    assert result.findings == ()
    assert not result.grants_closure_evidence


def test_strong_short_echo_is_bound_to_the_admitted_snapshot_and_invocation():
    original = replace(_input(), repository="example/project", pr_number=6229, round_id="ab12" * 8, attempt_id="0:129", audited_head_sha="")
    contract = replace(original.contract, adopted_identity="revision-1")
    original = replace(original, contract=contract)
    admitted = original.bind_contract_echo(contract.identity)
    prompt = build_review_prompt(admitted)
    assert "contract_identity=S129\n" in prompt
    assert contract.identity not in prompt
    payload = dict(_identity(original), repository="example/project", pr_number=6229, open_epoch=0, attempt_sequence=0, audited_head_sha=original.head_sha, result="PASS", findings=[])
    legacy = json.dumps(payload)
    assert parse_review_result(legacy, original, "codex/model").is_complete
    assert not parse_review_result(legacy, admitted, "codex/model").is_complete
    for invalid in (contract.identity[:-1], contract.identity[:10], "S12", "S130", None):
        bad = json.dumps(dict(payload, contract_identity=invalid))
        for expected in (admitted, original):
            assert parse_review_result(bad, expected, "codex/model").diagnostic == "Mismatched or missing contract_identity"

    payload["contract_identity"] = "S129"
    answer = json.dumps(payload)
    parsed = parse_review_result(answer, admitted, "codex/model")
    assert parsed.is_complete and parsed.verdict == "PASS"
    assert parsed.contract_identity == contract.identity
    assert parsed.reviewer_provenance == "codex/model"
    assert not parse_review_result(answer, original, "codex/model").is_complete
    duplicate = '{"contract_identity":"S129",' + answer[1:]
    assert not parse_review_result(duplicate, admitted, "codex/model").is_complete
    for key in ("contract_identity", "round_id", "head_sha", "attempt_id", "policy_identity", "base_sha", "finding_set_revision"):
        bad_payload = payload.copy()
        del bad_payload[key]
        assert parse_review_result(json.dumps(bad_payload), admitted, "codex/model").diagnostic == f"Mismatched or missing {key}"
        bad_payload[key] = 6230 if key == "pr_number" else "wrong"
        assert parse_review_result(json.dumps(bad_payload), admitted, "codex/model").diagnostic == f"Mismatched or missing {key}"

    revised = replace(contract, adopted_identity="revision-2")
    for swapped in (replace(admitted, contract=revised), replace(admitted, pr_number=6230)):
        assert parse_review_result(answer, swapped, "codex/model").diagnostic == "Unavailable review contract binding"
        with pytest.raises(ValueError, match="Unavailable"):
            build_review_prompt(swapped)
    with pytest.raises(ValueError, match="Conflicting"):
        original.bind_contract_echo(revised.identity)
    successor = replace(original, contract=revised, attempt_id="0:999999999", round_id="cd34" * 8).bind_contract_echo(revised.identity)
    assert "contract_identity=S999999999\n" in build_review_prompt(successor)
    assert not parse_review_result(answer, successor, "codex/model").is_complete
    with pytest.raises(ValueError, match="Unavailable"):
        replace(original, attempt_id="0:1000000000").bind_contract_echo(contract.identity)


def test_strong_short_echo_accepts_only_required_fields_and_checks_optional_metadata():
    original = replace(_input(), repository="example/project", pr_number=6229, round_id="ab12" * 8, attempt_id="2:129", open_epoch=2, audited_head_sha="")
    admitted = original.bind_contract_echo(original.contract.identity)
    payload = dict(_identity(original), contract_identity="S129", result="PASS", findings=[])
    parsed = parse_review_result(json.dumps(payload), admitted, "codex/model")
    assert parsed.is_complete and parsed.verdict == "PASS"
    assert (parsed.repository, parsed.pr_number, parsed.open_epoch, parsed.attempt_sequence) == ("example/project", 6229, 2, 0)
    assert parsed.contract_identity == original.contract.identity
    for key, value in {"repository": "other/project", "pr_number": 6230, "open_epoch": 1, "attempt_sequence": False, "audited_head_sha": "f" * 40}.items():
        response = json.dumps({**payload, key: value})
        assert parse_review_result(response, admitted, "codex/model").diagnostic == f"Mismatched or missing {key}"


def test_strong_inconclusive_reason_cannot_replace_identity_failure():
    expected = _input()
    payload = {**_identity(expected), "head_sha": "stale", "result": "INCONCLUSIVE", "findings": [], "inconclusive_reason": "RUNTIME"}
    result = parse_review_result(json.dumps(payload), expected, "reviewer/model")
    assert result.diagnostic == "Mismatched or missing head_sha"
    assert not result.is_complete
    assert result.inconclusive_reason == ""
