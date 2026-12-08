"""Generation-bound parent submission lifecycle and production-path tests."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.decomposition_analyzer import AffectedIssue, DecompositionAnalysisResult, DecompositionFinding, DecompositionIssue, analyze_issue_decomposition
from auto_coder.decomposition_validation_lifecycle import DecompositionValidationLifecycle
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.requirement_contract import build_normative_issue_manifest
from auto_coder.specification_analyzer import SpecificationAnalysisResult, SpecificationFinding
from auto_coder.specification_repair_rounds import AuthoritativeRepairState
from auto_coder.specification_validation_lifecycle import SpecificationValidationLifecycle
from auto_coder.util.gh_cache import GitHubClient, is_implementation_ready
from tests.objective_submission_fakes import record_owner_submission

PARENT_BODY = "## Objective\nCoordinate the tracked child behaviors."
CHILD_BODY = "## Objective\n\nPreserve the tested issue behavior.\n\n## Requirements\n- REQ-001: Deliver the first behavior."
SET_FINDING = DecompositionFinding(
    "missing_requirement_ownership",
    (AffectedIssue(10, ("REQ-001",)),),
    "No child owns the behavior.",
    "Assign the behavior to a child.",
)
CHILD_FINDING = SpecificationFinding("material_ambiguity", ("REQ-001",), "Behavior is ambiguous.", "Define it.", "", "")


def issue(number, title, body, *, ready=False, state="open", issue_id=None):
    return {
        "id": issue_id or number * 10,
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "labels": [{"name": "implementation-ready"}] if ready else [],
        "sub_issues_summary": {"total": 0},
        "created_at": "2020-01-01T00:00:00Z",
    }


def decomposition_issues(parent, children):
    def adapt(item):
        return DecompositionIssue(build_normative_issue_manifest(item["number"], item["title"], item["body"]), item["body"])

    return adapt(parent), [adapt(child) for child in children]


def configured_engine(tmp_path, github, set_result, child_result):
    engine = AutomationEngine(github, AutomationConfig())
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 1, tmp_path / "slots.json")
    engine._decomposition_validators["owner/repo"] = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", set_result)
    engine._specification_validators["owner/repo"] = SpecificationValidationLifecycle("owner/repo", "provider/model", tmp_path / "children.json", child_result)
    return engine


REVIEWER_LOGIN = "auto-coder-reviewer[bot]"
REVIEWER_APP_ID = 990001


def _stub_reviewer_publication(github):
    """Give a MagicMock ``github`` double a working App-publication surface.

    Without this, ``publish_issue_review_comment``/``reviewer_app_identity``
    auto-vivify as MagicMocks: a "successful" call would return a MagicMock
    instead of a real ``PublicationReceipt``, which fails to serialize once
    the lifecycle tries to persist it (Issue #2026).
    """
    from auto_coder.github_app_reviewer import ReviewerAppIdentity
    from auto_coder.issue_review_publication import PublicationReceipt

    counter = {"n": 0}

    def _publish(_repo, _number, _body, _authorize_fn):
        counter["n"] += 1
        return PublicationReceipt(counter["n"], REVIEWER_LOGIN, REVIEWER_APP_ID)

    github.publish_issue_review_comment.side_effect = _publish
    github.reviewer_app_identity.return_value = ReviewerAppIdentity(login=REVIEWER_LOGIN, app_id=REVIEWER_APP_ID)


def relationship_github(parent, children):
    github = MagicMock()
    snapshots = {parent["number"]: parent, **{child["number"]: child for child in children}}
    github.get_direct_sub_issues_strict.side_effect = lambda _repo, number: [dict(child) for child in children] if number == parent["number"] else []
    github.get_parent_issue_details_strict.side_effect = lambda _repo, number: dict(parent) if number in snapshots and number != parent["number"] else None
    github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, number: dict(snapshots[number])
    github.get_issue_comments_strict.return_value = []
    github.has_linked_pr.return_value = False
    github.get_issue_timeline.return_value = []
    _stub_reviewer_publication(github)
    return github


def test_identity_is_order_independent_and_only_specification_inputs_invalidate(tmp_path):
    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json")
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    first = issue(11, "First", CHILD_BODY)
    second = issue(12, "Second", CHILD_BODY, state="closed")

    baseline = gate.identity(parent, [first, second])
    assert baseline == gate.identity({**parent, "labels": [], "state": "closed"}, [{**second, "state": "open"}, first])
    assert baseline != gate.identity({**parent, "body": PARENT_BODY + "\nEdited"}, [first, second])
    assert baseline != gate.identity(parent, [{**first, "title": "Edited"}, second])
    assert baseline != gate.identity(parent, [first])


def test_ready_survives_restart_error_retries_and_concurrent_analysis_coalesces(tmp_path):
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "First", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    calls = Mock(side_effect=[DecompositionAnalysisResult("ERROR", error="outage"), DecompositionAnalysisResult("READY")])
    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", calls)
    identity = gate.identity(parent, children)
    assert gate.decide(identity, parent_input, child_inputs).verdict == "ERROR"
    assert gate.decide(identity, parent_input, child_inputs).verdict == "READY"
    restarted = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", Mock(side_effect=AssertionError("must reuse")))
    assert restarted.decide(identity, parent_input, child_inputs).verdict == "READY"

    concurrent_path = tmp_path / "concurrent.json"
    barrier = Barrier(2)
    count = 0
    lock = Lock()

    def analyze(_parent, _children):
        nonlocal count
        with lock:
            count += 1
        return DecompositionAnalysisResult("READY")

    shared = DecompositionValidationLifecycle("owner/repo", "provider/model", concurrent_path, analyze)

    def run(_value):
        barrier.wait()
        return shared.decide(identity, parent_input, child_inputs).verdict

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, range(2))) == ["READY", "READY"]
    assert count == 1


def test_production_lifecycle_preserves_first_set_baseline_and_passes_applied_history(tmp_path):
    parent = issue(10, "Original parent", PARENT_BODY, ready=True)
    children = [issue(11, "Original child", CHILD_BODY)]
    prompts = []
    responses = [
        '{"verdict":"BLOCKED","remediation":"EDIT_IN_PLACE","findings":[{"category":"missing_requirement_ownership","affected_issues":[{"issue_number":10,"requirement_ids":[]}],"explanation":"No child owns the parent behavior.","clarification":"Assign it to child 11."}]}',
        '{"verdict":"READY","remediation":"NONE","findings":[]}',
    ]

    def analyze(parent_input, child_inputs):
        return analyze_issue_decomposition(parent_input, child_inputs, prompt_runner=lambda prompt: prompts.append(prompt) or responses.pop(0))

    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", analyze)
    parent_input, child_inputs = decomposition_issues(parent, children)
    first = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
    github = relationship_github(parent, children)
    assert gate.apply_blocked(github, first, lambda _number: (parent, children)) is None

    edited_parent = {**parent, "title": "Edited parent", "body": PARENT_BODY + "\n\n## Context\nNew prose"}
    edited_children = [{**children[0], "title": "Edited child"}]
    edited_parent_input, edited_child_inputs = decomposition_issues(edited_parent, edited_children)
    second = gate.decide(gate.identity(edited_parent, edited_children), edited_parent_input, edited_child_inputs)

    assert second.verdict == "READY"
    assert "Original parent" in prompts[1]
    assert "Original child" in prompts[1]
    assert "Edited parent" in prompts[1]
    assert '"remediation": "EDIT_IN_PLACE"' in prompts[1]
    history = gate.history_store._read()["10"]
    assert history["baseline"].count("Original parent") == 1
    assert "Edited parent" not in history["baseline"]
    assert len(history["applied_outcomes"]) == 1


def test_contract_free_parent_reaches_objective_evidence_capture_without_workaround(tmp_path):
    """A structurally valid, contract-free parent reaches ordinary decomposition
    validation and Objective-evidence acquisition without requiring every
    supplied member, including the parent, to carry a valid implementation
    Requirements manifest (Issue #1953, REQ-003)."""
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    calls = Mock(return_value=DecompositionAnalysisResult("READY"))
    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", calls)
    identity = gate.identity(parent, children)
    assert gate.decide(identity, parent_input, child_inputs).verdict == "READY"

    anchor_state = gate.objective_store._read()["10"]["objective_anchor"]
    assert anchor_state["state"] == "ANCHORED"
    assert anchor_state["original_text"] == "Coordinate the tracked child behaviors."

    changed_parent = {**parent, "body": "## Objective\nA different purpose entirely."}
    changed_parent_input, _ = decomposition_issues(changed_parent, children)
    changed_identity = gate.identity(changed_parent, children)
    decision = gate.decide(changed_identity, changed_parent_input, child_inputs)
    assert decision.verdict == "BLOCKED"
    assert decision.findings[0].category == "objective_conflict"
    assert decision.findings[0].affected_issues[0].issue_number == 10


def test_decomposition_repair_budget_is_generation_bound_and_independent_from_child(tmp_path):
    """AS-003/004/009 exercise authoritative set application and shared durable storage."""
    blocked = DecompositionAnalysisResult("BLOCKED", (SET_FINDING,), remediation="EDIT_IN_PLACE")
    path = tmp_path / "sets.json"
    gate = DecompositionValidationLifecycle("owner/repo", "policy-a", path, lambda *_args: blocked)
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    decision = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
    github = relationship_github(parent, children)
    assert gate.apply_blocked(github, decision, lambda _number: (parent, children)) is None

    policy_rerun = DecompositionValidationLifecycle("owner/repo", "policy-b", path, lambda *_args: blocked)
    rerun = policy_rerun.decide(policy_rerun.identity(parent, children), parent_input, child_inputs)
    assert policy_rerun.apply_blocked(github, rerun, lambda _number: (parent, children)) is None
    assert policy_rerun.repair_rounds.count("decomposition", 10) == 0
    assert policy_rerun.repair_rounds.count("individual", 11) == 0
































def test_strict_membership_keeps_closed_child_and_reuses_ready_after_restart(tmp_path):
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    first = issue(11, "First", CHILD_BODY, state="open")
    second = issue(12, "Second", CHILD_BODY)
    members = [first, second]

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return [dict(member) for member in members]

    github = MagicMock()
    strict_client = GitHubClient("token")
    github.get_direct_sub_issues_strict.side_effect = lambda repo, number: GitHubClient.get_direct_sub_issues_strict(strict_client, repo, number)
    snapshots = {10: parent, 11: first, 12: second}
    github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, number: dict(snapshots[number])
    calls = Mock(return_value=DecompositionAnalysisResult("READY"))
    with patch("auto_coder.util.gh_cache._caching_request", return_value=Response()):
        engine = AutomationEngine(github, AutomationConfig())
        initial = engine._fetch_authoritative_decomposition_set("owner/repo", 10)
        assert initial is not None and [item["number"] for item in initial[1]] == [11, 12]
        gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", calls)
        parent_input, child_inputs = decomposition_issues(*initial)
        identity = gate.identity(*initial)
        assert gate.decide(identity, parent_input, child_inputs).verdict == "READY"
        first["state"] = "closed"
        restarted_engine = AutomationEngine(github, AutomationConfig())
        after_close = restarted_engine._fetch_authoritative_decomposition_set("owner/repo", 10)
        assert after_close is not None and [item["number"] for item in after_close[1]] == [11, 12]
        restarted = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", Mock(side_effect=AssertionError("must reuse")))
        assert restarted.identity(*after_close) == identity
        assert restarted.decide(identity, parent_input, child_inputs).verdict == "READY"
    assert calls.call_count == 1


def test_engine_validator_model_change_reuses_persisted_set(monkeypatch, tmp_path):
    """Issue #2081, REQ-001/REQ-004: a backend/model-only change reuses the durable decision.

    The engine-owned per-repository cache (``_get_decomposition_validator``)
    must not rebuild the lifecycle, and the resulting identity must not
    change, for an execution-routing-only configuration change; the durable
    READY decision is returned without a new analyzer call.
    """
    monkeypatch.setenv("AUTO_CODER_SPECIFICATION_VALIDATION_ROOT", str(tmp_path))
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    with patch("auto_coder.automation_engine.configured_provider_identity", return_value="provider/model-a"):
        first_engine = AutomationEngine(MagicMock(), AutomationConfig())
        first_gate = first_engine._get_decomposition_validator("owner/repo")
    first_gate.analyzer = lambda *_args: DecompositionAnalysisResult("READY")
    first_identity = first_gate.identity(parent, children)
    assert first_gate.decide(first_identity, parent_input, child_inputs).verdict == "READY"

    calls = Mock(side_effect=AssertionError("must reuse"))
    with patch("auto_coder.automation_engine.configured_provider_identity", return_value="provider/model-b"):
        restarted_engine = AutomationEngine(MagicMock(), AutomationConfig())
        restarted_gate = restarted_engine._get_decomposition_validator("owner/repo")
    restarted_gate.analyzer = calls
    changed_identity = restarted_gate.identity(parent, children)
    assert changed_identity == first_identity
    assert restarted_gate.decide(changed_identity, parent_input, child_inputs).verdict == "READY"
    calls.assert_not_called()








def test_closed_parent_cannot_publish_pause_or_create_continuation_episode(tmp_path):
    """REQ-007/008/009: open parent submission is authority, not semantic identity."""
    blocked = DecompositionAnalysisResult("BLOCKED", (SET_FINDING,), remediation="EDIT_IN_PLACE")
    path = tmp_path / "sets.json"
    gate = DecompositionValidationLifecycle("owner/repo", "policy", path, lambda *_args: blocked)

    for generation in range(3):
        parent = issue(10, "Parent", PARENT_BODY + f"\n{generation}", ready=True)
        children = [issue(11, "Child", CHILD_BODY)]
        parent_input, child_inputs = decomposition_issues(parent, children)
        decision = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
        applied = gate.authorize_automatic_repair(
            decision,
            lambda: True,
            lambda: None,
            lambda parent=parent, binding=decision.identity.key: AuthoritativeRepairState(parent["body"], binding),
        )
        assert applied.automatic_repair_authorized
        assert applied.observation == "NO_CONTRACT_CHANGE"

    trigger_parent = issue(10, "Parent", PARENT_BODY + "\ntrigger", ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(trigger_parent, children)
    trigger = gate.decide(gate.identity(trigger_parent, children), parent_input, child_inputs)
    closed_trigger = {**trigger_parent, "state": "closed"}
    github = relationship_github(closed_trigger, children)
    assert gate.apply_blocked(github, trigger, lambda _number: (closed_trigger, children)) is None
    assert not gate.repair_rounds.is_paused("decomposition", 10, gate._repair_generation(trigger))
    assert github.add_comment_to_issue.call_count == 0
    assert github.remove_labels.call_count == 0

    # Establish the pause only after open authority is restored.
    assert gate.apply_blocked(relationship_github(trigger_parent, children), trigger, lambda _number: (trigger_parent, children)) is None
    assert gate.repair_rounds.is_paused("decomposition", 10, gate._repair_generation(trigger))

    corrected_parent = issue(10, "Parent", PARENT_BODY + "\ncorrected", ready=True, state="closed")
    corrected_input, child_inputs = decomposition_issues(corrected_parent, children)
    corrected = gate.decide(gate.identity(corrected_parent, children), corrected_input, child_inputs)
    closed_github = relationship_github(corrected_parent, children)
    assert gate.apply_blocked(closed_github, corrected, lambda _number: (corrected_parent, children)) is None
    assert gate.repair_rounds.count("decomposition", 10) == 3
    assert closed_github.add_comment_to_issue.call_count == 0
    assert closed_github.remove_labels.call_count == 0


@pytest.mark.parametrize(
    ("after_values", "expected"),
    [
        ((PARENT_BODY, False, True, True), "SUPERSEDED"),
        ((PARENT_BODY + " changed", True, False, True), "SUPERSEDED"),
        ((PARENT_BODY + " invalid", True, True, False), "UNVERIFIED"),
        (None, "UNVERIFIED"),
    ],
)
def test_decomposition_repair_authority_precedes_content_comparison(tmp_path, after_values, expected):
    """REQ-005: ended set ownership and invalid manifests are not changes."""
    blocked = DecompositionAnalysisResult("BLOCKED", (SET_FINDING,), remediation="EDIT_IN_PLACE")
    gate = DecompositionValidationLifecycle("owner/repo", "policy", tmp_path / "sets.json", lambda *_args: blocked)
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    decision = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
    binding = decision.identity.key
    after = None if after_values is None else AuthoritativeRepairState(after_values[0], binding, *after_values[1:])
    reads = iter((AuthoritativeRepairState(PARENT_BODY, binding), after))

    result = gate.authorize_automatic_repair(decision, lambda: True, lambda: None, lambda: next(reads))

    assert result.observation == expected
    assert gate.repair_rounds.count("decomposition", 10) == 1


def test_decomposition_repair_rejects_stale_set_binding(tmp_path):
    blocked = DecompositionAnalysisResult("BLOCKED", (SET_FINDING,), remediation="EDIT_IN_PLACE")
    gate = DecompositionValidationLifecycle("owner/repo", "policy", tmp_path / "sets.json", lambda *_args: blocked)
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    decision = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
    editor = Mock()

    result = gate.authorize_automatic_repair(
        decision,
        lambda: True,
        editor,
        lambda: AuthoritativeRepairState(PARENT_BODY + " changed", "stale-binding"),
    )

    assert result.automatic_repair_authorized is False
    editor.assert_not_called()
    assert gate.repair_rounds.count("decomposition", 10) == 0


def test_decomposition_competing_worker_cannot_settle_live_editor(tmp_path):
    blocked = DecompositionAnalysisResult("BLOCKED", (SET_FINDING,), remediation="EDIT_IN_PLACE")
    gate = DecompositionValidationLifecycle("owner/repo", "policy", tmp_path / "sets.json", lambda *_args: blocked)
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    decision = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
    entered, release = Event(), Event()
    state = {"content": PARENT_BODY}
    results = []

    def edit() -> None:
        entered.set()
        assert release.wait(5)
        state["content"] = PARENT_BODY + " changed"

    reader = lambda: AuthoritativeRepairState(state["content"], decision.identity.key)
    worker = Thread(target=lambda: results.append(gate.authorize_automatic_repair(decision, lambda: True, edit, reader)))
    worker.start()
    assert entered.wait(5)
    competing = gate.authorize_automatic_repair(decision, lambda: True, Mock(), reader)
    assert competing.invocation_in_progress is True
    assert competing.observation is None
    release.set()
    worker.join(5)
    assert results[0].observation == "CONTRACT_CHANGED"




# ---------------------------------------------------------------------------
# Issue #2081: routing-independent decomposition policy identity, execution
# provenance, non-policy identity invariance, and legacy migration handling.
# ---------------------------------------------------------------------------


def test_closing_reopening_or_relabeling_child_does_not_change_identity_but_edit_does(tmp_path):
    """REQ-003: decomposition identity excludes parent/child state and labels; content changes it."""
    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json")
    parent_open = issue(10, "Parent", PARENT_BODY, ready=True, state="open")
    child_open = issue(11, "Child", CHILD_BODY, ready=False, state="open")
    baseline = gate.identity(parent_open, [child_open])

    child_closed = issue(11, "Child", CHILD_BODY, ready=False, state="closed")
    assert gate.identity(parent_open, [child_closed]) == baseline

    parent_closed = issue(10, "Parent", PARENT_BODY, ready=True, state="closed")
    assert gate.identity(parent_closed, [child_open]) == baseline

    child_relabeled = {**child_open, "labels": [{"name": "priority-high"}]}
    assert gate.identity(parent_open, [child_relabeled]) == baseline

    child_edited = issue(11, "Edited Child", CHILD_BODY, ready=False, state="open")
    assert gate.identity(parent_open, [child_edited]) != baseline

    parent_edited = issue(10, "Parent", PARENT_BODY + "\nedited", ready=True, state="open")
    assert gate.identity(parent_edited, [child_open]) != baseline


def test_decomposition_execution_provenance_captured_and_preserved_on_reuse(tmp_path):
    """REQ-005: provenance reflects the route effective when the analyzer starts, and reuse never relabels it."""
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    path = tmp_path / "sets.json"

    with patch("auto_coder.decomposition_validation_lifecycle.configured_provider_identity", return_value="route-a"):
        gate_a = DecompositionValidationLifecycle("owner/repo", "provider/model", path, lambda *_args: DecompositionAnalysisResult("READY"))
        identity = gate_a.identity(parent, children)
        decision = gate_a.decide(identity, parent_input, child_inputs)
    assert decision.evaluation_source == "model"
    assert decision.execution_provenance == "route-a"

    with patch("auto_coder.decomposition_validation_lifecycle.configured_provider_identity", return_value="route-b"):
        gate_b = DecompositionValidationLifecycle("owner/repo", "provider/model", path, Mock(side_effect=AssertionError("must reuse")))
        reused = gate_b.decide(identity, parent_input, child_inputs)
    assert reused.evaluation_source == "stored-decision-reuse"
    assert reused.execution_provenance == "route-a"


def test_decomposition_objective_conflict_never_calls_configured_provider_identity(tmp_path):
    """REQ-005: a local-only (Objective-integrity) decision records no provenance and never probes routing."""
    path = tmp_path / "sets.json"
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", path, lambda *_args: DecompositionAnalysisResult("READY"))
    first_identity = gate.identity(parent, children)
    first = gate.decide(first_identity, parent_input, child_inputs)
    assert first.verdict == "READY"

    edited_parent = issue(10, "Parent", PARENT_BODY.replace("Coordinate the tracked child behaviors.", "Coordinate something else entirely."), ready=True)
    edited_parent_input, edited_child_inputs = decomposition_issues(edited_parent, children)
    edited_identity = gate.identity(edited_parent, children)
    with patch("auto_coder.decomposition_validation_lifecycle.configured_provider_identity", side_effect=AssertionError("must not be called for a local-only decision")):
        decision = gate.decide(edited_identity, edited_parent_input, edited_child_inputs)
    assert decision.verdict == "BLOCKED"
    assert decision.evaluation_source == "local-only"
    assert decision.execution_provenance is None


def test_individual_prompt_change_invalidates_only_individual_policy(tmp_path, monkeypatch):
    """AS-003: changing only the individual prompt invalidates individual decisions without touching decomposition policy."""
    from auto_coder import decomposition_validation_lifecycle as decomp_module
    from auto_coder import specification_validation_lifecycle as spec_module

    prompts = {"issue": {"adversarial_specification_analysis": "Prompt A", "adversarial_decomposition_analysis": "Decomposition Prompt"}}
    monkeypatch.setattr(spec_module, "load_prompts", lambda: prompts)
    monkeypatch.setattr(decomp_module, "load_prompts", lambda: prompts)

    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    before_individual = SpecificationValidationLifecycle("owner/repo", "provider/model", tmp_path / "children.json").identity(11, "Child", CHILD_BODY)
    before_decomposition = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json").identity(parent, children)

    prompts["issue"]["adversarial_specification_analysis"] = "Prompt B (decision-affecting change)"

    after_individual = SpecificationValidationLifecycle("owner/repo", "provider/model", tmp_path / "children.json").identity(11, "Child", CHILD_BODY)
    after_decomposition = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json").identity(parent, children)

    assert after_individual != before_individual
    assert after_decomposition == before_decomposition

    prompts["issue"]["adversarial_decomposition_analysis"] = "Decomposition Prompt B (decision-affecting change)"
    after_decomposition_prompt_change = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json").identity(parent, children)
    assert after_decomposition_prompt_change != after_decomposition


def test_legacy_decomposition_record_is_retained_but_not_authoritative(tmp_path):
    """AS-005/REQ-006/REQ-007/REQ-009: a pre-migration decomposition record is retained and diagnosed, never silently reused."""
    path = tmp_path / "sets.json"
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    probe = DecompositionValidationLifecycle("owner/repo", "provider/model", path)
    identity = probe.identity(parent, children)

    from dataclasses import asdict as dataclass_asdict

    legacy_policy_identity = hashlib.sha256(b"legacy-combined-provider-and-prompt-hash").hexdigest()
    legacy_identity = json.loads(json.dumps(dataclass_asdict(identity)))
    legacy_identity["policy_identity"] = legacy_policy_identity
    legacy_key = hashlib.sha256(json.dumps(legacy_identity, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                legacy_key: {
                    "identity": legacy_identity,
                    "verdict": "READY",
                    "findings": [],
                    "findings_published": False,
                    "readiness_removed": False,
                    "remediation": "NONE",
                    "remediation_reason": None,
                }
            }
        ),
        encoding="utf-8",
    )

    # Durable state this migration must never touch (REQ-007): pre-existing
    # decomposition review history for this parent number.
    history_path = path.with_name("decomposition_review_history.json")
    original_contract = json.dumps({"parent": {"issue_number": 10}, "direct_children": []})
    history_path.write_text(json.dumps({"10": {"baseline": original_contract, "applied_outcomes": ["legacy-outcome"], "applied_identity_keys": ["legacy-key"]}}), encoding="utf-8")

    calls = Mock(return_value=DecompositionAnalysisResult("READY"))
    live_gate = DecompositionValidationLifecycle("owner/repo", "provider/model", path, calls)
    with patch("auto_coder.decomposition_validation_lifecycle.logger") as mock_logger:
        fresh = live_gate.decide(identity, parent_input, child_inputs)

    assert fresh.verdict == "READY"
    assert calls.call_count == 1
    assert fresh.identity.key != legacy_key
    assert fresh.legacy_candidates_detected == 1
    assert mock_logger.warning.call_count == 1
    assert "legacy_policy_unproven" in mock_logger.warning.call_args.args[0]

    raw = json.loads(path.read_text())
    assert raw[legacy_key]["verdict"] == "READY"
    assert raw[legacy_key]["identity"]["policy_identity"] == legacy_policy_identity

    history_after = json.loads(history_path.read_text())
    assert history_after["10"]["baseline"] == original_contract
    assert history_after["10"]["applied_outcomes"] == ["legacy-outcome"]

    with patch("auto_coder.decomposition_validation_lifecycle.logger") as reuse_logger:
        restarted = DecompositionValidationLifecycle("owner/repo", "provider/model-b", path, Mock(side_effect=AssertionError("must reuse")))
        reused = restarted.decide(identity, parent_input, child_inputs)
    assert reused.verdict == "READY"
    assert reused.evaluation_source == "stored-decision-reuse"
    reuse_logger.warning.assert_not_called()


def test_legacy_findings_published_record_is_never_reposted_or_relabeled(tmp_path):
    """Issue #2026 REQ-008: a pre-App-routing findings_published record stays trusted-complete."""
    from dataclasses import replace

    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", lambda *_a: DecompositionAnalysisResult("BLOCKED", (SET_FINDING,), remediation="EDIT_IN_PLACE"))
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    decision = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
    legacy = replace(decision, findings_published=True, publication_schema_version=0, publication_receipt=None)
    gate.store.save(legacy)

    github = relationship_github(parent, children)
    assert gate.apply_blocked(github, legacy, lambda _number: (parent, children)) is None
    github.publish_issue_review_comment.assert_not_called()
    saved = gate.store.get(decision.identity)
    assert saved.findings_published is True
    assert saved.publication_schema_version == 0
    assert saved.publication_receipt is None


def test_post_change_record_with_missing_receipt_is_not_silently_grandfathered(tmp_path):
    """Issue #2026 REQ-008: a tagged post-change record without its receipt is re-verified, not trusted."""
    from dataclasses import replace

    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", lambda *_a: DecompositionAnalysisResult("BLOCKED", (SET_FINDING,), remediation="EDIT_IN_PLACE"))
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    decision = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
    corrupt = replace(decision, findings_published=True, publication_schema_version=1, publication_receipt=None)
    gate.store.save(corrupt)

    github = relationship_github(parent, children)
    assert gate.apply_blocked(github, corrupt, lambda _number: (parent, children)) is None
    github.publish_issue_review_comment.assert_called_once()
    saved = gate.store.get(decision.identity)
    assert saved.publication_receipt is not None


def test_repair_round_reconstruction_preserves_publication_receipt(tmp_path):
    """Issue #2026 REQ-003/REQ-008: a repair-round reason change must never drop an already-confirmed receipt.

    Found by adversarial review: the inline repair-round update in
    ``apply_blocked`` rebuilt the decision without copying
    ``publication_schema_version``/``publication_receipt`` whenever the
    repair round policy produced a different remediation/reason, silently
    downgrading an App-confirmed record to indistinguishable-from-legacy.
    """
    from dataclasses import replace
    from unittest.mock import patch as mock_patch

    from auto_coder.specification_repair_rounds import RepairRoundApplication

    gate = DecompositionValidationLifecycle("owner/repo", "provider/model", tmp_path / "sets.json", lambda *_a: DecompositionAnalysisResult("BLOCKED", (SET_FINDING,), remediation="EDIT_IN_PLACE"))
    parent = issue(10, "Parent", PARENT_BODY, ready=True)
    children = [issue(11, "Child", CHILD_BODY)]
    parent_input, child_inputs = decomposition_issues(parent, children)
    decision = gate.decide(gate.identity(parent, children), parent_input, child_inputs)
    receipt = {"comment_id": 42, "publisher_login": "auto-coder-reviewer[bot]", "publisher_app_id": 990001}
    confirmed = replace(decision, findings_published=True, publication_schema_version=1, publication_receipt=receipt)
    gate.store.save(confirmed)

    github = relationship_github(parent, children)
    with mock_patch.object(gate.repair_rounds, "apply", return_value=RepairRoundApplication("EDIT_IN_PLACE", 3, reason="automatic_repair_paused(repair_round_limit_reached)", paused=True)):
        assert gate.apply_blocked(github, confirmed, lambda _number: (parent, children)) is None

    saved = gate.store.get(decision.identity)
    assert saved.remediation_reason == "automatic_repair_paused(repair_round_limit_reached)"
    assert saved.publication_schema_version == 1
    assert saved.publication_receipt == receipt
    github.publish_issue_review_comment.assert_not_called()
