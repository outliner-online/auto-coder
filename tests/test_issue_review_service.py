"""Production-boundary regressions for the Issue Review worker lane (Issue #2054).

These tests cross the real engine admission/routing boundary, the real
specification/decomposition lifecycles (durable stores, evidence authority,
repair episodes, reissue stops), and the real Review worker lane, with only
the model transport faked. They cover REQ-011 slices mapping to AS-001,
AS-002, AS-004, AS-005, AS-006, AS-007, AS-008, AS-010, AS-011, and AS-013.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.decomposition_analyzer import DecompositionAnalysisResult
from auto_coder.decomposition_validation_lifecycle import DecompositionValidationLifecycle
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_review_rerun import ReviewSubject
from auto_coder.issue_stage_routing import REVIEW_STAGE
from auto_coder.parent_issue_reconciliation import ParentOperationalError
from auto_coder.specification_analyzer import SpecificationAnalysisResult, SpecificationFinding
from auto_coder.specification_validation_lifecycle import SpecificationValidationLifecycle
from auto_coder.validation_scheduler import ValidationScheduler
from tests.objective_submission_fakes import record_owner_submission

REPO = "owner/repo"
BODY = "## Objective\n\nShip the widget.\n\n## Requirements\n- REQ-001: Return the current value."
FINDING = SpecificationFinding("material_ambiguity", ("REQ-001",), "The current value is undefined.", "Define its source.", "", "")
REVIEWER_LOGIN = "auto-coder-reviewer[bot]"
REVIEWER_APP_ID = 990001


def ready_body(extra: str = "") -> str:
    return BODY + extra


class FakeGitHub:
    """Dict-backed authoritative GitHub double with effect tracking."""

    def __init__(self, issues, parents=None):
        self.issues = {int(snap["number"]): dict(snap) for snap in issues}
        self.parents = dict(parents or {})
        self.comments: list[tuple[int, str]] = []
        self.removals: list[tuple[int, tuple[str, ...]]] = []

    def snapshot(self, number, *, ready=True, state="open", body=None, labels=None, title="Title"):
        snap = {"number": number, "id": number * 10, "title": title, "body": BODY if body is None else body, "state": state}
        names = list(labels) if labels is not None else (["implementation-ready"] if ready else [])
        snap["labels"] = [{"name": name} for name in names]
        if number in self.parents:
            snap["parent_issue_number"] = self.parents[number]
        return snap

    def get_issue_dispatch_snapshot_strict(self, _repo, number):
        return dict(self.issues[number])

    def get_direct_sub_issues_strict(self, _repo, number):
        children = [n for n, p in self.parents.items() if p == number]
        return [dict(self.issues[n]) for n in sorted(children)]

    def get_parent_issue_details_strict(self, _repo, number):
        parent = self.parents.get(number)
        return {"number": parent} if parent is not None else None

    def get_issue_comments_strict(self, _repo, number):
        return [{"id": index + 1, "body": body, "user": {"login": REVIEWER_LOGIN}, "performed_via_github_app": {"id": REVIEWER_APP_ID}} for index, (n, body) in enumerate(self.comments) if n == number]

    def add_comment_to_issue(self, _repo, number, body):
        self.comments.append((number, body))

    def publish_issue_review_comment(self, _repo, number, body, authorize_fn):
        from auto_coder.issue_review_publication import PublicationReceipt

        comment_id = len(self.comments) + 1
        self.comments.append((number, body))
        return PublicationReceipt(comment_id, REVIEWER_LOGIN, REVIEWER_APP_ID)

    def reviewer_app_identity(self, _repo):
        from auto_coder.github_app_reviewer import ReviewerAppIdentity

        return ReviewerAppIdentity(login=REVIEWER_LOGIN, app_id=REVIEWER_APP_ID)

    def remove_labels(self, _repo, number, labels, item_type="issue"):
        assert item_type == "issue"
        self.removals.append((number, tuple(labels)))
        current = self.issues[number]
        removed = set(labels)
        current["labels"] = [entry for entry in current["labels"] if entry["name"] not in removed]


def spec_lifecycle(tmp_path: Path, analyzer, name="spec.json", policy="provider/model"):
    return SpecificationValidationLifecycle(REPO, policy, tmp_path / name, analyzer)


def decomp_lifecycle(tmp_path: Path, analyzer, name="decomp.json", policy="provider/model"):
    return DecompositionValidationLifecycle(REPO, policy, tmp_path / name, analyzer)


def engine_with_lane(tmp_path: Path, github, spec_analyzer, decomp_analyzer=None, monkeypatch=None):
    from auto_coder.github_pending_work import PendingWorkStore

    store = PendingWorkStore(tmp_path / "pending-work.sqlite3")
    if monkeypatch is not None:
        monkeypatch.setattr("auto_coder.specification_validation_lifecycle.get_pending_work_store", lambda repository: store)
        monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(tmp_path / "routing.sqlite3"))
        monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    config = AutomationConfig(repo_name=REPO)
    engine = AutomationEngine(github, config=config)
    engine._specification_validators[REPO] = spec_lifecycle(tmp_path, spec_analyzer)
    engine._decomposition_validators[REPO] = decomp_lifecycle(tmp_path, decomp_analyzer or Mock(return_value=DecompositionAnalysisResult("READY")))
    record_owner_submission(REPO, *github.issues.values(), store=engine._specification_validators[REPO].objective_store)
    return engine


def test_production_specification_parser_classifies_responses(tmp_path):
    from auto_coder.requirement_contract import build_normative_issue_manifest
    from auto_coder.specification_analyzer import parse_specification_analysis_response

    manifest = build_normative_issue_manifest(1, "Title", BODY)
    assert manifest.error is None

    valid_ready = '{"verdict": "READY", "remediation": "NONE", "findings": []}'
    assert parse_specification_analysis_response(valid_ready, manifest).verdict == "READY"

    valid_blocked = '{"verdict": "BLOCKED", "remediation": "EDIT_IN_PLACE", "findings": [{' '"category": "material_ambiguity", "requirement_ids": ["REQ-001"], ' '"explanation": "Undefined.", "clarification": "Define it.", ' '"counterexample": "", "missing_normative_boundary": ""}]}'
    blocked = parse_specification_analysis_response(valid_blocked, manifest)
    assert blocked.verdict == "BLOCKED" and blocked.remediation == "EDIT_IN_PLACE"

    cases = [
        '{"verdict": "READY", "remediation": "NONE", "findings": [], "findings": []}',
        '{"verdict": "MAYBE", "remediation": "NONE", "findings": []}',
        '{"verdict": "READY", "remediation": "NONE", "findings": [{"category": "material_ambiguity", "requirement_ids": ["REQ-001"], "explanation": "x", "clarification": "y", "counterexample": "", "missing_normative_boundary": ""}]}',
        '{"verdict": "BLOCKED", "remediation": "EDIT_IN_PLACE", "findings": []}',
        '{"verdict": "BLOCKED", "remediation": "NONE", "findings": [{"category": "material_ambiguity", "requirement_ids": ["REQ-001"], "explanation": "x", "clarification": "y", "counterexample": "", "missing_normative_boundary": ""}]}',
        '{"verdict": "BLOCKED", "remediation": "EDIT_IN_PLACE", "findings": [{"category": "unknown_category", "requirement_ids": ["REQ-001"], "explanation": "x", "clarification": "y", "counterexample": "", "missing_normative_boundary": ""}]}',
        '{"verdict": "BLOCKED", "remediation": "EDIT_IN_PLACE", "findings": [{"category": "material_ambiguity", "requirement_ids": ["REQ-999"], "explanation": "x", "clarification": "y", "counterexample": "", "missing_normative_boundary": ""}]}',
        "not json at all",
    ]
    for raw in cases:
        assert parse_specification_analysis_response(raw, manifest).verdict == "ERROR", raw


def test_production_specification_analyzer_crosses_prompt_and_parser(tmp_path):
    from auto_coder.objective_evidence import ObjectiveAnchorStore
    from auto_coder.requirement_contract import build_normative_issue_manifest
    from auto_coder.specification_analyzer import analyze_issue_specification, individual_review_evidence
    from auto_coder.specification_validation_lifecycle import IndividualReviewHistoryStore

    manifest = build_normative_issue_manifest(1, "Title", BODY)
    history = IndividualReviewHistoryStore(REPO, tmp_path / "history.json")
    import json as _json

    from auto_coder.specification_analyzer import IndividualReviewEvidence

    contract = _json.dumps({"issue_number": 1, "title": "Title", "body": BODY, "requirements": [{"requirement_id": "REQ-001", "text": "Return the current value."}]})
    baseline = history.evidence(1, contract).baseline
    anchors = ObjectiveAnchorStore(REPO, tmp_path / "history.json")
    evidence = IndividualReviewEvidence(baseline, (), anchors.capture(1, BODY, "individual-current-snapshot:v1"))

    seen: list[str] = []

    def runner(prompt: str) -> str:
        seen.append(prompt)
        return '{"verdict":"READY","remediation":"NONE","findings":[],' '"finding_dispositions":[],"coverage":[' '{"boundary":"REQ-001","status":"FRESH","no_impact_reason":""},' '{"boundary":"contract-wide","status":"FRESH","no_impact_reason":""}]}'

    with individual_review_evidence(evidence):
        result = analyze_issue_specification(manifest, BODY, prompt_runner=runner)
    assert result.verdict == "READY"
    assert len(seen) == 1 and "REQ-001" in seen[0]

    def bad_runner(_prompt: str) -> str:
        return '{"verdict": "READY", "remediation": "NONE", "findings": [{"category": "nope"}]}'

    with individual_review_evidence(evidence):
        malformed = analyze_issue_specification(manifest, BODY, prompt_runner=bad_runner)
    assert malformed.verdict == "ERROR"


def test_production_decomposition_parser_classifies_responses():
    from auto_coder.decomposition_analyzer import DecompositionIssue, parse_decomposition_analysis_response
    from auto_coder.requirement_contract import build_normative_issue_manifest

    parent = DecompositionIssue(build_normative_issue_manifest(1, "Parent", "## Objective\n\nCoordinate."), "## Objective\n\nCoordinate.")
    child = DecompositionIssue(build_normative_issue_manifest(2, "Child", BODY), BODY)
    assert parent.manifest.error is None and child.manifest.error is None

    valid = '{"verdict": "READY", "remediation": "NONE", "findings": []}'
    assert parse_decomposition_analysis_response(valid, parent, (child,)).verdict == "READY"

    cases = [
        '{"verdict": "READY", "remediation": "NONE", "findings": [{"category": "missing_requirement_ownership", "affected_issues": [{"issue_number": 1, "requirement_ids": []}], "explanation": "x", "clarification": "y"}]}',
        '{"verdict": "BLOCKED", "remediation": "EDIT_IN_PLACE", "findings": []}',
        '{"verdict": "BLOCKED", "remediation": "EDIT_IN_PLACE", "findings": [{"category": "nope", "affected_issues": [{"issue_number": 2, "requirement_ids": ["REQ-001"]}], "explanation": "x", "clarification": "y"}]}',
        '{"verdict": "BLOCKED", "remediation": "EDIT_IN_PLACE", "findings": [{"category": "cross_issue_contradiction", "affected_issues": [{"issue_number": 99, "requirement_ids": ["REQ-001"]}], "explanation": "x", "clarification": "y"}]}',
        "not json",
    ]
    for raw in cases:
        assert parse_decomposition_analysis_response(raw, parent, (child,)).verdict == "ERROR", raw


@pytest.mark.parametrize("state", ["open", "closed"])
@pytest.mark.parametrize("role", ["standalone", "tracking", "child"])
def test_historical_ready_review_and_queued_rerun_are_inert_across_restart(tmp_path, monkeypatch, role, state):
    github = FakeGitHub([])
    github.issues[1] = github.snapshot(1, state=state)
    if role != "standalone":
        github.parents[2] = 1
        github.issues[2] = github.snapshot(2)
    number = 2 if role == "child" else 1
    calls = Mock(return_value=SpecificationAnalysisResult("READY"))
    engine = engine_with_lane(tmp_path, github, calls, monkeypatch=monkeypatch)
    lifecycle = engine._get_specification_validator(REPO)
    subject = ReviewSubject(REPO, "individual", number)
    lifecycle.reruns.accept("before-cutover", (subject,))
    before = lifecycle.reruns.authority(subject)
    snapshots = {n: dict(row) for n, row in github.issues.items()}
    from auto_coder.issue_stage_routing import ReviewRequirement, review_classification

    engine.issue_stage_routing.reconcile(review_classification(REPO, number, "old-generation", 0, True, [ReviewRequirement("individual", number, "old-identity")]))
    arrival = engine.issue_stage_routing.get(REPO, REVIEW_STAGE, number)
    assert arrival is not None
    for controller in (engine, engine_with_lane(tmp_path, github, calls, monkeypatch=monkeypatch)):
        controller._route_issue_stages_authoritatively(REPO, number, github.issues[number])
        assert controller.pump_issue_review_lane(REPO) == []
        assert controller._recover_issue_review_reruns(REPO) == ()
        with pytest.raises(ValueError, match="specification pull request"):
            controller.accept_issue_review_rerun("after-cutover", (subject,))
        assert controller.issue_stage_routing.get(REPO, REVIEW_STAGE, number) == arrival
    assert lifecycle.reruns.authority(subject) == before
    assert github.issues == snapshots and not github.comments and not github.removals
    calls.assert_not_called()
