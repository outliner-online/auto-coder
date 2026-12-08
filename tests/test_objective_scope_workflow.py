"""Joined owner scope request/decision, restart and ordinary Issue processing."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.decomposition_analyzer import DecompositionAnalysisResult
from auto_coder.decomposition_validation_lifecycle import DecompositionValidationLifecycle
from auto_coder.objective_evidence import ObjectiveEvidenceConflict, extract_objective
from auto_coder.specification_analyzer import SpecificationAnalysisResult
from auto_coder.specification_validation_lifecycle import SpecificationValidationLifecycle
from auto_coder.webhook_server import create_app
from tests.objective_submission_fakes import post_webhook

REPO = "owner/repo"
OWNER = {"id": 7001, "login": "issue-owner"}
SECRET = "synthetic-webhook-secret"


def issue_body(text, requirements=True):
    return "## Objective\n" + text + ("\n\n## Requirements\nREQ-001: Deliver the behavior." if requirements else "")


class IssueGitHub:
    """Only synthetic Issue snapshots; provider execution is a separate test port."""

    def __init__(self, family=False):
        self.issue = {"id": 7100, "number": 71, "title": "Work", "body": issue_body("Purpose A"), "state": "open", "user": OWNER, "created_at": "2020-01-01T00:00:00Z", "updated_at": "2026-12-04T10:00:00Z", "labels": [{"name": "implementation-ready"}]}
        self.parent = {**self.issue, "id": 7000, "number": 70, "title": "Tracking", "body": issue_body("Coordinate the child.", False)} if family else None
        if family:
            self.issue["body"] = "Parent-Issue: #70\nBlocked-By:\n\n" + self.issue["body"]

    def get_issue_dispatch_snapshot_strict(self, _repository, number):
        return dict(self.issue if number == 71 else self.parent)

    def get_direct_sub_issues_strict(self, _repository, number):
        return [dict(self.issue)] if self.parent and number == 70 else []

    def get_parent_issue_details_strict(self, _repository, number):
        return dict(self.parent) if self.parent and number == 71 else None

    def get_item_type_strict(self, _repository, _number):
        return "issue"

    def get_all_sub_issues(self, *_args):
        return []

    def has_linked_pr(self, *_args):
        return False

    def get_issue_timeline(self, *_args):
        return []


class OwnerWorkflow:
    def __init__(self, github):
        self.github = github
        self.calls = []
        self.receipts = {}
        self.clock = datetime.now(timezone.utc).replace(microsecond=0)
        self.comment_times = {}
        self.reopen()

    def reopen(self):
        self.engine = AutomationEngine(self.github, AutomationConfig(repo_name=REPO, issue_allowlist=[7001]))
        self.engine._specification_validators[REPO] = SpecificationValidationLifecycle(REPO, "fixture", analyzer=self.review)
        self.engine._decomposition_validators[REPO] = DecompositionValidationLifecycle(REPO, "fixture", analyzer=lambda *_args: DecompositionAnalysisResult("READY"))
        with patch("auto_coder.webhook_server.init_dashboard"):
            self.app = create_app(self.engine, REPO, github_secret=SECRET)

    @property
    def store(self):
        return self.engine._get_specification_validator(REPO).objective_store

    def review(self, manifest, body):
        self.calls.append((manifest.issue_number, self.store.require_confirmed_submission(manifest.issue_number, body).original_text))
        return SpecificationAnalysisResult("READY")

    def historical_submission(self, member=None):
        member = member or self.github.issue
        self.store.capture_submission(member["number"], member["body"], f"accepted-before-cutover:{member['id']}")

    def ready(self, member=None, delivery="owner-ready"):
        member = member or self.github.issue
        return post_webhook(self.app, {"action": "labeled", "repository": {"full_name": REPO}, "issue": dict(member), "sender": OWNER, "label": {"name": "implementation-ready"}}, delivery, SECRET)

    def command(self, action, request_id, comment_id, *, issue=None, timestamp=None, preflight_identity=None):
        selected = dict(issue or self.github.issue)
        text = extract_objective(selected["body"]).text
        revision = hashlib.sha256(selected["body"].encode()).hexdigest()
        challenge = self.receipts.get(request_id, {}).get("preflight_identity", "") if preflight_identity is None else preflight_identity
        suffix = f" {challenge}" if action == "confirm" and challenge else ""
        created = timestamp or self.comment_times.setdefault(comment_id, datetime.now(timezone.utc).replace(microsecond=0).isoformat())
        payload = {"action": "created", "repository": {"full_name": REPO}, "issue": selected, "sender": OWNER, "comment": {"id": comment_id, "user": OWNER, "created_at": created, "updated_at": created, "body": f"/auto-coder objective-{action} {request_id} {revision}{suffix}\n{text}"}}
        response = post_webhook(self.app, payload, f"comment-{comment_id}", SECRET, event_type="issue_comment")
        if action == "preflight" and response.status_code == 200:
            self.receipts[request_id] = response.json()["objective_decision"]
        return response


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    return OwnerWorkflow(IssueGitHub())


def test_missing_original_can_be_confirmed_with_exact_selected_revision_after_restart(workflow):
    w = workflow
    w.github.issue["body"] = issue_body("Submitted without Requirements", False)
    with pytest.raises(ValueError, match="unavailable"):
        w.store.require_confirmed_submission(71, w.github.issue["body"])
    prepared = w.command("preflight", "first", 100)
    assert prepared.status_code == 200
    assert prepared.json()["objective_decision"]["assessment"] == "confirm_missing_original"
    assert w.store.has_confirmed_submission(71) is False
    w.reopen()
    # A new owner comment can retrieve the same durable assessment after
    # restart through the normal entrypoint; it never refreshes its expiry.
    pending_bytes = w.store.path.read_bytes()
    assert w.command("preflight", "first", 102).json() == prepared.json()
    assert w.store.path.read_bytes() == pending_bytes
    accepted = w.command("confirm", "first", 103)
    assert accepted.status_code == 200
    assert accepted.json()["objective_decision"]["status"] == "accepted"
    before = w.store.path.read_bytes()
    assert w.command("confirm", "first", 103).status_code == 200
    assert w.store.path.read_bytes() == before
    w.reopen()
    w.github.issue["body"] = issue_body("Later unapproved wording")
    anchor = w.store.require_confirmed_submission(71, w.github.issue["body"])
    assert anchor.original_text == "Submitted without Requirements"
    assert anchor.current.text == "Later unapproved wording"
    w.engine._route_issue_stages_authoritatively(REPO, 71, w.github.issue)
    w.engine.pump_issue_review_lane(REPO, max_items=1)
    assert w.calls == []


@pytest.mark.parametrize("family", [False, True])
def test_scope_decision_fences_old_reply_without_authorizing_coding(tmp_path, monkeypatch, family):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    w = OwnerWorkflow(IssueGitHub(family))
    if family:
        w.historical_submission(w.github.parent)
        assert w.ready(w.github.parent, "parent-ready").status_code == 200
    w.historical_submission()
    assert w.ready().status_code == 200
    submitted_a = dict(w.github.issue)
    original = json.loads(w.store.path.read_text())["71"]["objective_anchor"]
    w.github.issue["body"] = w.github.issue["body"].replace("Purpose A", "Purpose B")
    selected_b = dict(w.github.issue)
    assert w.ready(delivery="conflicting-ready-b").status_code == 200
    before_preflight = json.loads(w.store.path.read_text())["71"]
    assert before_preflight["objective_anchor"]["original_text"] == "Purpose A"
    assert "objective_scope_preflights" not in before_preflight
    assert w.command("confirm", "scope-b", 199).status_code == 409
    prepared = w.command("preflight", "scope-b", 200)
    receipt = prepared.json()["objective_decision"]
    pending_bytes = w.store.path.read_bytes()
    assert w.command("preflight", "scope-b", 200).json() == prepared.json()
    assert w.store.path.read_bytes() == pending_bytes
    assert receipt["assessment"] == "replace_scope"
    assert receipt["previous_text"] == "Purpose A"
    assert receipt["selected_text"] == "Purpose B"
    with pytest.raises(ObjectiveEvidenceConflict, match="scope decision is pending"):
        w.store.require_confirmed_submission(71, w.github.issue["body"])
    w.reopen()
    confirmed = w.command("confirm", "scope-b", 201)
    assert confirmed.status_code == 200
    assert confirmed.json()["objective_decision"]["scope_identity"] == receipt["scope_identity"]
    record = json.loads(w.store.path.read_text())["71"]["objective_anchor"]
    assert record["predecessor"]["original_text"] == original["original_text"]
    assert record["predecessor"]["source_identity"] == original["source_identity"]
    preflight = json.loads(w.store.path.read_text())["71"]["objective_scope_preflights"]["scope-b"]
    assert record["preflight_identity"] == preflight["preflight_identity"]
    assert record["original_text"] == "Purpose B"
    assert record["decision_identity"] == "github-issue-comment:201:issue-owner:7001:issue-owner"
    assert w.ready(submitted_a).status_code == 200
    assert w.store.require_confirmed_submission(71, w.github.issue["body"]).original_text == "Purpose B"
    w.reopen()
    with patch.object(w.engine, "_process_single_candidate_reserved", return_value=CandidateProcessingResult("issue", 71, "Work", True, ["fixture handoff"])) as dispatch:
        result = w.engine._process_single_candidate_unified(REPO, Candidate("issue", dict(w.github.issue), 0, issue_number=71), w.engine.config)
    assert not result.success and result.target_reason
    assert w.calls == []
    dispatch.assert_not_called()
    if family:
        assert w.store.require_confirmed_submission(70, w.github.parent["body"]).original_text == "Coordinate the child."
    w.github.issue["body"] = w.github.issue["body"].replace("Purpose B", "Purpose C")
    assert w.command("preflight", "scope-c", 300).status_code == 200
    confirmed_c = w.command("confirm", "scope-c", 301)
    assert confirmed_c.status_code == 200
    assert confirmed_c.json()["objective_decision"]["scope_identity"] != receipt["scope_identity"]
    assert w.command("confirm", "scope-b", 201, issue=selected_b).status_code == 409
    assert w.store.require_confirmed_submission(71, w.github.issue["body"]).original_text == "Purpose C"


@pytest.mark.parametrize("change", ["revision", "predecessor", "expired", "old-comment"])
def test_scope_confirmation_requires_the_still_current_preflight(workflow, monkeypatch, change):
    w = workflow
    w.historical_submission()
    assert w.ready().status_code == 200
    w.github.issue["body"] = issue_body("Purpose B")
    prepared = w.command("preflight", "scope-b", 200)
    assert prepared.status_code == 200
    selected_b = dict(w.github.issue)
    kwargs = {}
    if change == "revision":
        w.github.issue["body"] += "\n\n## Context\nNew revision."
    elif change == "predecessor":
        w.github.issue["body"] = issue_body("Purpose C")
        assert w.command("preflight", "scope-c", 300).status_code == 200
        assert w.command("confirm", "scope-c", 301).status_code == 200
        kwargs["issue"] = selected_b
    elif change == "expired":
        expiry = prepared.json()["objective_decision"]["expires_at"]
        monkeypatch.setattr("auto_coder.objective_scope.time", SimpleNamespace(time=lambda: expiry + 1))
    else:
        kwargs["timestamp"] = (w.clock - timedelta(seconds=1)).isoformat()
    rejected = w.command("confirm", "scope-b", 201, **kwargs)
    assert rejected.status_code == 409
    anchor = json.loads(w.store.path.read_text())["71"]["objective_anchor"]
    assert anchor["original_text"] == ("Purpose C" if change == "predecessor" else "Purpose A")
    assert w.calls == []


def test_owner_can_resolve_conflicting_sources_by_confirming_original_text(workflow):
    w = workflow
    w.historical_submission()
    assert w.ready().status_code == 200
    w.github.issue["body"] = issue_body("Conflicting proposal")
    from auto_coder.objective_evidence import ObjectiveEvidenceConflict

    with pytest.raises(ObjectiveEvidenceConflict):
        w.store.capture_submission(71, w.github.issue["body"], "historical-conflicting-source")
    assert w.ready(delivery="conflict").status_code == 200
    w.github.issue["body"] = issue_body("Purpose A")
    assert w.command("preflight", "retain-a", 400).json()["objective_decision"]["assessment"] == "confirm_original"
    assert w.command("confirm", "retain-a", 401).status_code == 200
    w.reopen()
    assert w.store.require_confirmed_submission(71, w.github.issue["body"]).original_text == "Purpose A"
    row = json.loads(w.store.path.read_text())["71"]["objective_anchor"]
    assert row["predecessor"]["conflicting_submissions"][0]["text"] == "Conflicting proposal"


def test_routine_issue_edit_does_not_request_a_scope_decision(workflow):
    w = workflow
    w.historical_submission()
    assert w.ready().status_code == 200
    w.github.issue["body"] = issue_body("Unrequested replacement")
    response = post_webhook(w.app, {"action": "edited", "repository": {"full_name": REPO}, "issue": dict(w.github.issue), "sender": OWNER}, "edit", SECRET)
    assert response.status_code == 200
    state = json.loads(w.store.path.read_text())["71"]
    assert "objective_scope_preflights" not in state
    assert state["objective_anchor"]["original_text"] == "Purpose A"


@pytest.mark.parametrize("verified, actor", [(False, OWNER), (True, {"id": 7002, "login": "collaborator"})])
def test_scope_requests_require_verified_owner_provenance(workflow, verified, actor):
    w = workflow
    if not verified:
        with patch("auto_coder.webhook_server.init_dashboard"):
            w.app = create_app(w.engine, REPO)
    selected = dict(w.github.issue)
    created = w.clock.isoformat()
    revision = hashlib.sha256(selected["body"].encode()).hexdigest()
    payload = {"action": "created", "repository": {"full_name": REPO}, "issue": selected, "sender": actor, "comment": {"id": 500, "user": actor, "created_at": created, "updated_at": created, "body": f"/auto-coder objective-preflight owner-request {revision}\nPurpose A"}}
    response = post_webhook(w.app, payload, "unapproved-scope-request", SECRET, event_type="issue_comment")
    assert response.status_code == 403
    assert w.store.has_confirmed_submission(71) is False
    assert w.store.is_legacy_migration_eligible(71) is False
    assert not w.store.path.exists()
    assert w.calls == []


def test_requested_preflight_and_accepted_decision_reach_mounted_issue_detail(workflow, monkeypatch):
    from auto_coder.execution_trace import TraceCollector, get_trace_collector
    from tests.test_dashboard_observability import _mounted_detail

    monkeypatch.setattr(TraceCollector, "_instance", None)
    w = workflow
    assert w.command("preflight", "visible", 600).status_code == 200
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=71)
    event = next(event for event in trace.events if event.stage_id == "issue.objective-scope-decision" and (event.facts or {}).get("phase") == "pending")
    assert event.outcome == "deferred"
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 71)
    assert "Owner Objective scope decision" in diagram
    assert "outcome: deferred" in diagram
    assert w.command("confirm", "visible", 601).status_code == 200
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=71)
    event = next(event for event in trace.events if event.stage_id == "issue.objective-scope-decision" and (event.facts or {}).get("phase") == "accepted")
    assert event.outcome == "completed"
    assert event.facts["request_id"] == "visible"
    assert w.receipts["visible"]["preflight_identity"] in event.facts["reason"]
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "issue", 71)
    assert "outcome: completed" in diagram


def test_confirmation_persistence_failure_can_redeliver_after_restart(workflow):
    w = workflow
    w.historical_submission()
    assert w.ready().status_code == 200
    w.github.issue["body"] = issue_body("Purpose B")
    assert w.command("preflight", "durable-b", 700).status_code == 200
    pending = w.store.path.read_bytes()
    with patch.object(w.store, "_write", side_effect=OSError("fixture disk failure")):
        assert w.command("confirm", "durable-b", 701).status_code == 503
    assert w.store.path.read_bytes() == pending
    w.reopen()
    assert w.command("confirm", "durable-b", 701).status_code == 200
    assert w.store.require_confirmed_submission(71, w.github.issue["body"]).original_text == "Purpose B"
    assert w.calls == []


def test_reply_written_before_assessment_cannot_later_consume_its_preflight(workflow):
    w = workflow
    w.historical_submission()
    assert w.ready().status_code == 200
    w.github.issue["body"] = issue_body("Purpose B")
    # The owner knows the request id/revision, but this reply predates the
    # server's assessment and has no returned preflight identity to reference.
    assert w.command("confirm", "delayed", 801, preflight_identity="").status_code == 409
    assert w.command("preflight", "delayed", 800).status_code == 200
    pending = w.store.path.read_bytes()
    assert w.command("confirm", "delayed", 801, preflight_identity="").status_code == 409
    assert w.store.path.read_bytes() == pending
    # A new, explicit owner decision names the assessed preflight from its
    # receipt; consuming the old already-created comment is not the workflow.
    assert w.command("confirm", "delayed", 802).status_code == 200
    assert w.store.require_confirmed_submission(71, w.github.issue["body"]).original_text == "Purpose B"
