"""Objective anchor extraction and production lifecycle regressions."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate, ExplicitTargetOutcome
from auto_coder.automation_engine import AutomationEngine
from auto_coder.decomposition_analyzer import DecompositionAnalysisResult, DecompositionIssue
from auto_coder.decomposition_validation_lifecycle import DecompositionValidationLifecycle
from auto_coder.objective_evidence import ObjectiveAnchorStore, ObjectiveEvidenceConflict, extract_objective, submission_source_identity
from auto_coder.requirement_contract import build_normative_issue_manifest
from auto_coder.specification_analyzer import SpecificationAnalysisResult, analyze_issue_specification
from auto_coder.specification_validation_lifecycle import SpecificationValidationLifecycle
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.webhook_server import create_app
from tests.objective_submission_fakes import post_webhook


def body(objective: str) -> str:
    return f"## Objective\n{objective}\n\n## Requirements\n- REQ-001: Preserve the value."


def issue(number: int, objective: str) -> DecompositionIssue:
    value = body(objective)
    return DecompositionIssue(build_normative_issue_manifest(number, f"Issue {number}", value), value)


def parent_body(objective: str) -> str:
    """A structurally valid tracking-parent body: Objective only, no Requirements."""
    return f"## Objective\n{objective}"


def parent_issue(number: int, objective: str) -> DecompositionIssue:
    value = parent_body(objective)
    return DecompositionIssue(build_normative_issue_manifest(number, f"Issue {number}", value), value)


def test_structural_extraction_preserves_prose_and_rejects_examples_and_duplicates():
    prose = "Use v1.2 for e.g. identifiers。\n  Keep interior spacing."
    assert extract_objective(f"```\n## Objective\nignored\n```\n> ## Objective\nquoted\n- ## Objective\nlisted\n## Objective  \t\n {prose} \r\n## Requirements\nx").text == prose
    assert extract_objective("## Objective\n\n## Requirements\nx").status == "INVALID"
    assert extract_objective("## Objective\none\n# Next\n## Objective\ntwo").status == "INVALID"
    assert extract_objective("~~~md\n## Objective\nexample\n~~~").status == "ABSENT"


def test_individual_production_lifecycle_keeps_original_and_current_separate(tmp_path):
    prompts = []
    first = body("Original purpose")
    edited = body("Replacement purpose")
    manifest = build_normative_issue_manifest(1857, "Anchor", first)

    def analyze(manifest, issue_body):
        return analyze_issue_specification(
            manifest,
            issue_body,
            prompt_runner=lambda prompt: prompts.append(prompt) or '{"verdict":"READY","remediation":"NONE","findings":[],"finding_dispositions":[],"coverage":[{"boundary":"REQ-001","status":"FRESH","no_impact_reason":""},{"boundary":"contract-wide","status":"FRESH","no_impact_reason":""}]}',
        )

    with patch("auto_coder.specification_validation_lifecycle.analyze_issue_specification", side_effect=analyze):
        first_result = SpecificationValidationLifecycle("owner/repo", "model-a", tmp_path / "decisions.json").decide(manifest, "Anchor", first)
        changed_result = SpecificationValidationLifecycle("owner/repo", "model-b", tmp_path / "decisions.json").decide(build_normative_issue_manifest(1857, "Anchor", edited), "Anchor", edited)

    assert first_result.verdict == "READY"
    assert changed_result.verdict == "BLOCKED"
    assert changed_result.findings[0].category == "objective_conflict"
    assert len(prompts) == 1
    assert "Original purpose" not in json.dumps([{"requirement_id": item.requirement_id, "text": item.text} for item in build_normative_issue_manifest(1857, "Anchor", edited).requirements])


def test_complete_set_captures_each_identity_and_restart_individual_reuses_child_anchor(tmp_path):
    parent, child = parent_issue(100, "Parent purpose"), issue(101, "Child purpose")
    parent_snapshot = {"id": 1000, "number": 100, "title": "Issue 100", "body": parent.body}
    child_snapshot = {"id": 1010, "number": 101, "title": "Issue 101", "body": child.body}
    set_gate = DecompositionValidationLifecycle("owner/repo", "model", tmp_path / "sets.json", lambda _parent, _children: DecompositionAnalysisResult("READY"))
    assert set_gate.decide(set_gate.identity(parent_snapshot, [child_snapshot]), parent, [child]).verdict == "READY"

    edited = body("New child purpose")
    captured = set_gate.objective_store.capture(101, edited, "individual-current-snapshot:v1")
    assert captured.original_text == "Child purpose"
    assert captured.current.text == "New child purpose"
    assert set_gate.objective_store.capture(100, parent.body, "individual-current-snapshot:v1").original_text == "Parent purpose"


def test_complete_set_rejects_parent_or_child_objective_tampering_before_cached_ready(tmp_path):
    parent, child = parent_issue(200, "Coordinate preview without applying it."), issue(201, "Project the draft without applying it.")
    snapshots = lambda p, c: (
        {"id": 2000, "number": 200, "title": "Parent", "body": p.body},
        [{"id": 2010, "number": 201, "title": "Child", "body": c.body}],
    )
    calls = []
    gate = DecompositionValidationLifecycle(
        "owner/repo",
        "model",
        tmp_path / "sets.json",
        lambda _parent, _children: calls.append("model") or DecompositionAnalysisResult("READY"),
    )
    original_snapshots = snapshots(parent, child)
    assert gate.decide(gate.identity(*original_snapshots), parent, [child]).verdict == "READY"

    for changed_parent, changed_child, affected in (
        (parent_issue(200, "Coordinate preview and apply it."), child, 200),
        (parent, issue(201, "Persist and project the draft."), 201),
    ):
        current = snapshots(changed_parent, changed_child)
        result = gate.decide(gate.identity(*current), changed_parent, [changed_child])
        assert result.verdict == "BLOCKED"
        assert result.remediation == "EDIT_IN_PLACE"
        assert result.findings[0].category == "objective_conflict"
        assert result.findings[0].affected_issues[0].issue_number == affected
        assert result.findings[0].affected_issues[0].requirement_ids == ()
    assert calls == ["model"]


def test_legacy_absence_concurrency_and_corrupt_baseline_fail_closed(tmp_path):
    path = tmp_path / "individual_review_history.json"
    legacy = json.dumps({"issue_number": 7, "title": "Legacy", "body": "## Requirements\n- REQ-001: Work.", "requirements": []})
    path.write_text(json.dumps({"7": {"baseline": legacy, "applied_outcomes": []}}))
    store = ObjectiveAnchorStore("owner/repo", path)
    assert store.capture(7, body("Added later"), "individual-current-snapshot:v1").state == "UNANCHORED"

    fresh = ObjectiveAnchorStore("owner/repo", tmp_path / "concurrent.json")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda value: fresh.capture(8, body(value), "current:v1").original_text, ("One", "Two")))
    assert len(set(results)) == 1
    assert ObjectiveAnchorStore("owner/repo", tmp_path / "concurrent.json").capture(8, body("Three"), "current:v1").original_text == results[0]

    path.write_text(json.dumps({"9": {"baseline": "not json", "applied_outcomes": []}}))
    called = []
    gate = SpecificationValidationLifecycle("owner/repo", "model", tmp_path / "decisions.json", lambda *_args: called.append(True) or SpecificationAnalysisResult("READY"))
    decision = gate.decide(build_normative_issue_manifest(9, "Broken", body("Latest")), "Broken", body("Latest"))
    assert decision.verdict == "ERROR"
    assert called == []


def test_production_lifecycle_blocks_anchor_tampering_before_model_or_cached_ready(tmp_path):
    path = tmp_path / "decisions.json"
    original = body("Render a preview without changing live state.")
    calls = []
    gate = SpecificationValidationLifecycle(
        "owner/repo",
        "model",
        path,
        lambda *_args: calls.append("model") or SpecificationAnalysisResult("READY"),
    )
    first_manifest = build_normative_issue_manifest(1858, "Preview", original)
    assert gate.decide(first_manifest, "Preview", original).verdict == "READY"

    variants = (
        body("Render and apply a preview."),
        "## Requirements\n- REQ-001: Preserve the value.",
        "## Objective\n\n## Requirements\n- REQ-001: Preserve the value.",
        original + "\n\n## Objective\nSecond purpose.",
    )
    for changed in variants:
        result = gate.decide(build_normative_issue_manifest(1858, "Preview", changed), "Preview", changed)
        assert result.verdict == "BLOCKED"
        assert result.remediation == "EDIT_IN_PLACE"
        assert len(result.findings) == 1
        finding = result.findings[0]
        assert finding.category == "objective_conflict"
        assert finding.requirement_ids == ()
        assert "Render a preview without changing live state." in finding.explanation
        assert "replacement Issue" in finding.clarification
    assert calls == ["model"]


def test_unanchored_production_issue_remains_reviewable_and_never_adopts_later_objective(tmp_path):
    path = tmp_path / "decisions.json"
    calls = []
    gate = SpecificationValidationLifecycle(
        "owner/repo",
        "model",
        path,
        lambda *_args: calls.append("model") or SpecificationAnalysisResult("READY"),
    )
    legacy = "## Requirements\n- REQ-001: Preserve the value."
    assert gate.decide(build_normative_issue_manifest(12, "Legacy", legacy), "Legacy", legacy).verdict == "READY"
    later = body("A later purpose")
    assert gate.decide(build_normative_issue_manifest(12, "Legacy", later), "Legacy", later).verdict == "READY"
    assert gate.objective_store.capture(12, later, "current:v1").state == "UNANCHORED"
    assert calls == ["model", "model"]


def test_confirmed_submission_survives_edit_redelivery_and_restart(tmp_path):
    path = tmp_path / "anchors.json"
    source = submission_source_identity(
        {"id": 7001, "updated_at": "2026-12-04T10:00:00Z"},
        "implementation-ready-issue-70",
    )
    store = ObjectiveAnchorStore("owner/repo", path)
    confirmed = store.capture_submission(70, body("Owner-confirmed purpose"), source)

    assert confirmed.original_text == "Owner-confirmed purpose"
    assert confirmed.source_identity == source
    reopened = ObjectiveAnchorStore("owner/repo", path)
    observed = reopened.capture(70, body("Later editable wording"), "individual-current-snapshot:v1")
    assert observed.original_text == "Owner-confirmed purpose"
    assert observed.current.text == "Later editable wording"
    assert reopened.capture_submission(70, body("Owner-confirmed purpose"), source) == confirmed

    required = ObjectiveAnchorStore("owner/repo", path).require_confirmed_submission(
        70,
        body("Later editable wording"),
    )
    assert required.original_text == "Owner-confirmed purpose"
    assert required.current.text == "Later editable wording"


def test_mutable_family_snapshot_cannot_supply_missing_child_submission(tmp_path):
    store = ObjectiveAnchorStore("owner/repo", tmp_path / "anchors.json")
    store.capture_submission(80, parent_body("Submitted parent"), "ready-webhook:parent-revision-a")

    with pytest.raises(ValueError, match="unavailable for Issue #81"):
        store.require_confirmed_submission(81, body("Mutable child snapshot"))

    assert store.require_confirmed_submission(80, parent_body("Edited parent")).original_text == "Submitted parent"


def test_equal_submission_promotes_legacy_observation_provenance(tmp_path):
    path = tmp_path / "anchors.json"
    store = ObjectiveAnchorStore("owner/repo", path)
    store.capture(82, body("Same purpose"), "individual-current-snapshot:v1")
    assert store.has_confirmed_submission(82) is False
    assert store.is_legacy_migration_eligible(82) is True
    assert store.is_legacy_migration_eligible(83) is False

    with pytest.raises(ValueError, match="unavailable for Issue #82"):
        store.require_confirmed_submission(82, body("Same purpose"))

    submitted_source = submission_source_identity(
        {"id": 8200, "updated_at": "2026-12-04T12:00:00Z"},
        "github-webhook:ready-82:issues:labeled:implementation-ready",
    )
    store.capture_submission(82, body("Same purpose"), submitted_source)
    assert store.has_confirmed_submission(82) is True
    assert store.is_legacy_migration_eligible(82) is False

    reopened = ObjectiveAnchorStore("owner/repo", path)
    confirmed = reopened.require_confirmed_submission(82, body("Same purpose"))
    assert confirmed.source_identity == submitted_source
    persisted = json.loads(path.read_text())["82"]["objective_anchor"]
    assert persisted["submission_sources"] == [submitted_source]
    assert persisted["observation_sources"] == ["individual-current-snapshot:v1"]


def test_label_delivery_and_restart_cannot_replace_a_historical_objective(tmp_path, monkeypatch):
    from tests.test_managed_issue_intake import PRODUCT, installation, run

    env = installation(tmp_path, monkeypatch, ())
    submitted = env.github.issues[7]
    store = env.engine._get_specification_validator(PRODUCT).objective_store
    store.capture_submission(7, submitted["body"], "accepted-before-cutover")
    original = store.path.read_bytes()
    changed = {**submitted, "body": body("Unconfirmed edit")}
    with patch("auto_coder.webhook_server.init_dashboard"):
        app = create_app(env.engine, PRODUCT, github_secret="fixture-secret")
    response = post_webhook(
        app,
        {
            "action": "labeled",
            "issue": changed,
            "label": {"name": "implementation-ready"},
            "repository": {"full_name": PRODUCT},
            "sender": submitted["user"],
        },
        "old-ready",
        "fixture-secret",
    )
    assert response.status_code == 200
    env.github.issues[7] = changed
    env.engine = AutomationEngine(env.github, env.config)
    result = run(env)
    assert not result.success and result.target_reason
    assert store.path.read_bytes() == original
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts and not env.sends


def test_owner_readiness_cannot_replace_without_supported_scope_preflight(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_CODER_SPECIFICATION_VALIDATION_ROOT", str(tmp_path / "validation"))
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))

    def submit(engine, objective, updated_at, delivery):
        issue_snapshot = {
            "id": 8700,
            "number": 87,
            "title": "Owner-confirmed scope",
            "body": body(objective),
            "state": "open",
            "created_at": "2026-12-04T10:00:00Z",
            "updated_at": updated_at,
            "labels": [{"name": "implementation-ready"}],
            "user": {"id": 7001, "login": "issue-owner"},
        }
        with patch("auto_coder.webhook_server.init_dashboard"):
            app = create_app(engine, "owner/repo", github_secret="fixture-secret")
        return post_webhook(
            app,
            {
                "action": "labeled",
                "issue": issue_snapshot,
                "label": {"name": "implementation-ready"},
                "repository": {"full_name": "owner/repo"},
                "sender": {"id": 7001, "login": "issue-owner"},
            },
            delivery,
            "fixture-secret",
        )

    first_engine = AutomationEngine(MagicMock(), AutomationConfig(repo_name="owner/repo"))
    assert submit(first_engine, "Revision A", "2026-12-04T12:00:00Z", "ready-87-a").status_code == 200
    first_store = first_engine._get_specification_validator("owner/repo").objective_store
    first_store.capture_submission(87, body("Revision A"), "accepted-before-cutover")
    with pytest.raises(ObjectiveEvidenceConflict):
        first_store.capture_submission(87, body("Revision B"), "attributable-source:pending-conflict")

    restarted = AutomationEngine(MagicMock(), AutomationConfig(repo_name="owner/repo"))
    # Timestamp-shaped metadata, readiness, and an owner actor are not preflight.
    assert submit(restarted, "Revision B", "2026-12-04T12:10:00Z", "ready-87-b").status_code == 200
    store = restarted._get_specification_validator("owner/repo").objective_store
    persisted = json.loads(store.path.read_text())["87"]
    assert persisted["objective_anchor"]["original_text"] == "Revision A"
    assert "objective_replacements" not in persisted
    with pytest.raises(ObjectiveEvidenceConflict, match="owner confirmation"):
        store.require_confirmed_submission(87, body("Revision B"))
    # Replaying the original decision cannot clear an unresolved scope change.
    assert submit(restarted, "Revision A", "2026-12-04T12:00:00Z", "ready-87-a").status_code == 200
    reopened = ObjectiveAnchorStore("owner/repo", store.path)
    with pytest.raises(ObjectiveEvidenceConflict):
        reopened.require_confirmed_submission(87, body("Revision A"))


@pytest.mark.parametrize("family", [False, True])
@pytest.mark.parametrize("submitted", [False, True])
def test_review_lane_requires_submission_before_creating_review_history(tmp_path, family, submitted):
    """A pending Review-lane job cannot manufacture legacy admission evidence."""
    first = {
        "id": 9100,
        "number": 91,
        "title": "Submitted purpose",
        "body": parent_body("Coordinate child work.") if family else body("Deliver the work."),
        "state": "open",
        "created_at": "2020-01-01T00:00:00Z",
        "updated_at": "2026-12-04T10:00:00Z",
        "labels": [{"name": "implementation-ready"}],
        "user": {"id": 7001, "login": "issue-owner"},
    }
    child = {**first, "id": 9200, "number": 92, "body": body("Deliver the child."), "labels": []}
    snapshots = {91: first, **({92: child} if family else {})}
    github = MagicMock()
    github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, number: dict(snapshots[number])
    github.get_direct_sub_issues_strict.side_effect = lambda _repo, number: [dict(child)] if family and number == 91 else []
    github.get_parent_issue_details_strict.side_effect = lambda _repo, number: dict(first) if family and number == 92 else None
    calls = []
    engine = AutomationEngine(github, AutomationConfig(repo_name="owner/repo", issue_allowlist=[7001]))
    engine._specification_validators["owner/repo"] = SpecificationValidationLifecycle("owner/repo", "model", tmp_path / "decisions.json", lambda *_args: calls.append("individual") or SpecificationAnalysisResult("READY"))
    engine._decomposition_validators["owner/repo"] = DecompositionValidationLifecycle("owner/repo", "model", tmp_path / "sets.json", lambda *_args: calls.append("set") or DecompositionAnalysisResult("READY"))
    store = engine._get_specification_validator("owner/repo").objective_store
    if submitted:
        with patch("auto_coder.webhook_server.init_dashboard"):
            app = create_app(engine, "owner/repo", github_secret="fixture-secret")
        for member in snapshots.values():
            response = post_webhook(
                app,
                {
                    "action": "labeled",
                    "issue": {**member, "labels": [{"name": "implementation-ready"}]},
                    "label": {"name": "implementation-ready"},
                    "repository": {"full_name": "owner/repo"},
                    "sender": {"id": 7001, "login": "issue-owner"},
                },
                f"review-{member['number']}",
                "fixture-secret",
            )
            assert response.status_code == 200
    engine._route_issue_stages_authoritatively("owner/repo", 91, first)
    engine.pump_issue_review_lane("owner/repo", max_items=1)
    assert calls == []
    for member in snapshots.values():
        assert not store.has_confirmed_submission(member["number"])
        assert not store.is_legacy_migration_eligible(member["number"])


@pytest.mark.parametrize("implementation_lane", [False, True])
def test_retained_ready_cannot_create_missing_submission_authority(tmp_path, implementation_lane):
    from auto_coder.specification_validation_lifecycle import ValidationDecision

    calls = MagicMock()
    engine = AutomationEngine(MagicMock(), AutomationConfig(repo_name="owner/repo"))
    validator = SpecificationValidationLifecycle("owner/repo", "model", tmp_path / "decisions.json", calls)
    engine._specification_validators["owner/repo"] = validator
    current = body("Current editable purpose")
    identity = validator.identity(93, "Retained", current)
    validator.store.save(ValidationDecision(identity, "READY"))
    retained = validator.store.path.read_bytes()
    engine._lane_context.implementation = implementation_lane

    decision, applied = engine._review_individual_via_lane("owner/repo", 93, "Retained", current, None, "fixture-resume")

    assert decision is None
    assert applied is False
    assert validator.store.path.read_bytes() == retained
    assert validator.objective_store.is_legacy_migration_eligible(93) is False
    assert validator.objective_store.has_confirmed_submission(93) is False
    calls.assert_not_called()
