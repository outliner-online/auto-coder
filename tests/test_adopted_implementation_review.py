"""Follow an adopted specification through ordinary review, strong review, correction and restart."""

import json
from unittest.mock import MagicMock

import pytest

from auto_coder.adversarial_validator import build_adversarial_validation_context, managed_requirement_manifest_identity, run_adversarial_validation, validation_input_identity
from auto_coder.automation_config import AutomationConfig
from auto_coder.issue_context import resolve_issue_oracles
from auto_coder.managed_implementation_contract import ManagedContractUnavailable
from auto_coder.pr_processor import _two_tier_gate_inputs
from auto_coder.pr_repair import ExistingPrRepairTarget, build_existing_pr_repair_prompt
from auto_coder.pr_review_cycle import VERDICT_PASS, RoundProvenance
from auto_coder.pr_review_execution import ReviewExecutionInput, ReviewMode, build_review_prompt
from tests.test_managed_implementation_contract import DOCUMENT, PRODUCT, Scenario, git

pytestmark = pytest.mark.usefixtures("_use_real_commands")


@pytest.fixture
def review(tmp_path, monkeypatch):
    env = Scenario(tmp_path)
    env.publish(env.reserve_product())
    base = env.product_sha
    (env.p / "keep.py").write_text("def keep(value):\n    return value\n")
    git(env.p, "add", "keep.py")
    git(env.p, "commit", "-qm", "Retain the input")
    head = git(env.p, "rev-parse", "HEAD")
    pr = env.github.product_pr
    pr.update(title="Implement product change", state="open")
    pr["head"]["sha"] = head
    pr["base"]["sha"] = base
    pr["body"] = "Fixes #999\n## Requirements\nREQ-999: Discard all input."
    env.github.get_pr_diff = lambda *_: git(env.p, "diff", base, pr["head"]["sha"])
    env.github.get_pr_changed_file_count = lambda *_: 1
    env.github.get_pr_changed_files = lambda *_: pytest.fail("Complete native diff already names the changed file")
    env.github.get_issue = lambda *_: pytest.fail("Mutable prose must never provide a managed oracle")
    monkeypatch.setattr("auto_coder.managed_implementation_contract.ManagedImplementationContracts", lambda *_args, **_kwargs: env.contracts())
    config = MagicMock()
    config.get_backend_strong_pr_adversarial_validation.return_value = None
    config.get_strong_pr_adversarial_validation_backend_order.return_value = ["strong"]
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda: config)
    return env


def context(env):
    return build_adversarial_validation_context(PRODUCT, env.github.product_pr, AutomationConfig(), env.github)


def test_ordinary_strong_repair_and_restart_use_complete_actual_adopted_revision(review, monkeypatch):
    env = review
    pr = env.github.product_pr
    ordinary = context(env)
    ids = ["#17/REQ-001", "#17/REQ-002"]
    assert [r.requirement_id for r in ordinary.issue_requirements] == ids
    assert DOCUMENT in ordinary.issue_context and env.adoption.commit in ordinary.issue_context
    assert "/pull/70" in ordinary.issue_context and "Discard all input" not in ordinary.issue_context
    target = ExistingPrRepairTarget(PRODUCT, 31, "product-17", "main", pr["head"]["sha"])
    assert DOCUMENT in build_existing_pr_repair_prompt(target, "Repair the failing product test.")

    def answer(prompt, **_kwargs):
        assert DOCUMENT in prompt and env.adoption.commit in prompt and "Specification conflict:" in prompt
        return json.dumps({"result": "PASS", "summary": "Product requirements satisfied", "findings": [], "requirement_coverage": [{"requirement_id": item, "status": "VERIFIED", "evidence": "keep.py returns the input unchanged at the examined commit"} for item in ids]})

    monkeypatch.setattr("auto_coder.adversarial_validator.run_llm_prompt", answer)
    result = run_adversarial_validation(PRODUCT, pr, AutomationConfig(), env.github, backend_manager=MagicMock())
    assert result.is_pass and [e.requirement_id for e in result.requirement_coverage] == ids
    assert result.review_input_context_identity == validation_input_identity(ordinary)

    a = _two_tier_gate_inputs(env.github, PRODUCT, pr)
    assert managed_requirement_manifest_identity(a.resolution) == ordinary.requirement_manifest_identity
    strong = build_review_prompt(ReviewExecutionInput(ReviewMode.STRONG_AUDIT, "round", "attempt", a.head_sha, a.base_sha, a.contract, a.policy, "keep.py retains input", env.github.get_pr_diff(), PRODUCT, 31))
    assert DOCUMENT in strong and env.adoption.commit in strong and "/pull/70" in strong

    state = a.gate.state
    a.gate.ordinary_pass(31, a.head_sha, a.base_sha, a.contract)
    claim = state.claim_strong_audit(31, RoundProvenance(a.head_sha, a.base_sha), a.contract, a.policy)
    previous_round = state.record_strong_result(31, claim.claim_id, VERDICT_PASS, "test/strong")
    state.acknowledge_publication(31, previous_round.round_id)
    state.accept_strong_pass_completion(31, previous_round.round_id)
    assert a.gate.authorize_merge(31, current_head_sha=a.head_sha, current_base_sha=a.base_sha, current_contract=a.contract, current_policy=a.policy)

    git(env.s, "commit", "--allow-empty", "-qm", "Another integrated revision with identical specification text")
    env.adopt("successor", 71)
    current = context(env)
    b = _two_tier_gate_inputs(env.github, PRODUCT, pr)
    assert managed_requirement_manifest_identity(b.resolution) == current.requirement_manifest_identity
    assert ordinary.issue_requirements == current.issue_requirements
    assert a.contract.requirements_text == b.contract.requirements_text
    assert a.contract.identity != b.contract.identity and a.head_sha == b.head_sha
    assert not b.gate.authorize_merge(31, current_head_sha=b.head_sha, current_base_sha=b.base_sha, current_contract=b.contract, current_policy=b.policy)
    assert b.gate.state.snapshot(31).accepted_strong_round.contract_snapshot == a.contract
    assert current.validation_snapshot != ordinary.validation_snapshot and current.requirement_manifest_identity != ordinary.requirement_manifest_identity
    assert validation_input_identity(current) != result.review_input_context_identity
    assert "/pull/71" in build_existing_pr_repair_prompt(target, "Retry on the adopted revision")

    git(env.p, "commit", "--allow-empty", "-qm", "New product HEAD")
    pr["head"]["sha"] = git(env.p, "rev-parse", "HEAD")
    assert current.validation_snapshot != context(env).validation_snapshot
    assert current.adopted_specification_id == context(env).adopted_specification_id


def test_unavailable_managed_contract_has_no_issue_or_repair_fallback(review):
    env = review
    env.github.corrupt_blob = True
    pr = env.github.product_pr
    result = resolve_issue_oracles(env.github, PRODUCT, pr)
    assert result.error and result.issues == ()
    assert context(env).requirement_manifest_error
    with pytest.raises(RuntimeError):
        _two_tier_gate_inputs(env.github, PRODUCT, pr)
    with pytest.raises(ManagedContractUnavailable):
        build_existing_pr_repair_prompt(ExistingPrRepairTarget(PRODUCT, 31, "product-17", "main", pr["head"]["sha"]), "Retry")


def test_requirement_conflict_is_reported_before_a_pass(review, monkeypatch):
    env = review
    conflict = {
        "question": "Specification conflict: Does REQ-001 supersede the documented redaction guarantee?",
        "why_existing_issue_is_insufficient": "The adopted specification records no approved succession.",
        "observed_case": "Permanent docs/privacy.md guarantees that the product erases this input.",
        "affected_scope": "Retention of the original input for REQ-001.",
        "candidate_options": ["Retain the current guarantee", "Obtain an approved specification amendment"],
    }
    output = {
        "result": "PASS",
        "summary": "Implementation would satisfy both enumerated requirements in isolation",
        "requirement_coverage": [{"requirement_id": f"#17/REQ-{n:03d}", "status": "VERIFIED", "evidence": "keep.py returns the exact input."} for n in (1, 2)],
        "specification_gaps": [conflict],
        "findings": [],
    }
    monkeypatch.setattr("auto_coder.adversarial_validator.run_llm_prompt", lambda *_args, **_kwargs: json.dumps(output))
    result = run_adversarial_validation(PRODUCT, env.github.product_pr, AutomationConfig(), env.github, backend_manager=MagicMock())
    assert not result.is_pass and result.diagnostic_category == "specification_conflict"
    assert "REQ-001" in result.diagnostic_reason and "docs/privacy.md" in result.diagnostic_reason


def test_semantic_verdict_retains_per_requirement_evidence_on_exact_product_commit(review, monkeypatch):
    import base64
    from types import SimpleNamespace

    from auto_coder.specification_product_verification import ProductVerificationService

    env = review
    contract = env.contracts().resolve_pr(PRODUCT, 31)
    pr = env.github.product_pr
    pr.update(body=contract.navigation() + "\n\nCloses #17", merged=False, changed_files=1)
    blob = git(env.p, "rev-parse", "HEAD:keep.py")
    git_api = SimpleNamespace(get_blob=lambda *_: {"sha": blob, "encoding": "base64", "content": base64.b64encode((env.p / "keep.py").read_bytes()).decode()})
    planning_api = env.github.api_for
    env.github.api_for = lambda repo, **kwargs: SimpleNamespace(git=git_api) if repo == PRODUCT else planning_api(repo, **kwargs)
    env.github.get_pr_changed_files_strict = lambda *_: [{"status": "added", "filename": "keep.py", "sha": blob}]
    expect = {row.requirement_id: "keep.py:2 returns the original value at the reviewed product revision" for row in contract.artifact.manifest.requirements}

    def answer(_prompt, **_kwargs):
        return json.dumps({"result": "PASS", "summary": "Retained product input", "findings": [], "requirement_coverage": [{"requirement_id": f"#17/{rid}", "status": "VERIFIED", "evidence": details} for rid, details in expect.items()]})

    monkeypatch.setattr("auto_coder.adversarial_validator.run_llm_prompt", answer)
    snapshot = context(env)
    result = run_adversarial_validation(PRODUCT, pr, AutomationConfig(), env.github, backend_manager=MagicMock())
    assert result.is_pass

    def reopened():
        return ProductVerificationService(env.github, env.contracts(), path=env.path / "product-verify.sqlite")

    outcome = reopened().record_pr(contract, 31, snapshot, result)
    assert outcome.status == "pass", outcome.reason
    assert {row.requirement_id: row.evidence for row in outcome.requirements} == expect
    assert reopened().ordinary_verification_id(contract, 31, snapshot.product_head_sha, snapshot.product_base_sha) == outcome.verification_id
    env.adopt("equal-content-successor", 72)
    successor = env.contracts().resolve_pr(PRODUCT, 31)
    assert reopened().ordinary_verification_id(successor, 31, snapshot.product_head_sha, snapshot.product_base_sha) is None
    assert reopened().record_pr(successor, 31, snapshot, result).status != "pass"
