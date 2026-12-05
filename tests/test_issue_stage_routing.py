import asyncio
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from auto_coder.automation_config import AutomationConfig, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.decomposition_analyzer import DecompositionAnalysisResult
from auto_coder.decomposition_validation_lifecycle import DecompositionDecision, DecompositionValidationLifecycle
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.issue_review_rerun import ReviewSubject
from auto_coder.issue_stage_routing import (
    IMPLEMENTATION_STAGE,
    REVIEW_STAGE,
    ContractIdentity,
    IssueStageRoutingStore,
    ReviewRequirement,
    family_review_generation,
    implementation_classification,
    implementation_generation,
    issue_priority,
    review_classification,
    standalone_review_generation,
)
from auto_coder.requirement_contract import build_normative_issue_manifest
from auto_coder.specification_analyzer import SpecificationAnalysisResult
from auto_coder.specification_validation_lifecycle import SpecificationValidationLifecycle, ValidationDecision
from auto_coder.util.gh_cache import OpenGitHubEntities, OpenGitHubIssue
from tests.objective_submission_fakes import record_owner_submission

REPO = "owner/repo"


def persist_individual_ready(
    lifecycle: SpecificationValidationLifecycle,
    number: int,
    title: str,
    body: str,
    relationship=None,
) -> None:
    original = lifecycle.analyzer
    lifecycle.analyzer = lambda *_args: SpecificationAnalysisResult("READY")
    try:
        lifecycle.decide(build_normative_issue_manifest(number, title, body), title, body, relationship)
    finally:
        lifecycle.analyzer = original


def contract(number: int, body: str = "body", role: str = "standalone") -> ContractIdentity:
    return ContractIdentity(REPO, number, number * 10, f"Issue {number}", body, role)


def requirement(number: int, verdict: str | None = None, *, category: str = "individual", in_flight: bool = False) -> ReviewRequirement:
    return ReviewRequirement(category, number, f"{category}-{number}", verdict, in_flight)


def test_review_generation_excludes_status_priority_and_filters_terminal_work(tmp_path):
    store = IssueStageRoutingStore(tmp_path / "routing.sqlite3")
    target = contract(1)
    requirements = (requirement(1, "READY"), requirement(2), requirement(3, "BLOCKED"), requirement(4, "ERROR"), requirement(5, in_flight=True))
    generation = standalone_review_generation(target, requirements)

    first = store.reconcile(review_classification(REPO, 1, generation, 0, True, requirements), now=10)
    assert first is not None
    assert first.remaining_identity_keys == ("individual-2", "individual-4")
    assert first.arrival == 1

    changed_status = tuple(requirement(item.subject_number, "BLOCKED" if item.subject_number == 2 else item.verdict, in_flight=item.in_flight) for item in requirements)
    assert standalone_review_generation(target, changed_status) == generation
    updated = store.reconcile(review_classification(REPO, 1, generation, 7, True, changed_status), now=99)
    assert updated is not None
    assert updated.arrival == first.arrival
    assert updated.priority == 7
    assert updated.remaining_identity_keys == ("individual-4",)


def test_closed_target_revocation_is_repository_scoped_and_retires_owned_children(tmp_path):
    store = IssueStageRoutingStore(tmp_path / "routing.sqlite3")
    requirements = ()
    store.reconcile(review_classification(REPO, 10, "parent-review", 0, True, (requirement(10),)))
    store.reconcile(implementation_classification(REPO, 10, "parent-implementation", 0, True, requirements))
    store.reconcile(implementation_classification(REPO, 11, "owned-child", 0, True, requirements, family_parent_number=10))
    store.reconcile(implementation_classification(REPO, 12, "rebound-child", 0, True, requirements, family_parent_number=20))
    store.reconcile(implementation_classification("other/repo", 11, "other-repository", 0, True, requirements, family_parent_number=10))

    store.revoke_closed_target(REPO, 10)

    assert store.get(REPO, REVIEW_STAGE, 10) is None
    assert store.get(REPO, IMPLEMENTATION_STAGE, 10) is None
    assert store.get(REPO, IMPLEMENTATION_STAGE, 11) is None
    assert store.get(REPO, IMPLEMENTATION_STAGE, 12) is not None
    assert store.get("other/repo", IMPLEMENTATION_STAGE, 11) is not None


def test_closed_target_revocation_rolls_back_partial_lane_cleanup_on_write_failure(tmp_path):
    store = IssueStageRoutingStore(tmp_path / "routing.sqlite3")
    store.reconcile(review_classification(REPO, 10, "parent-review", 0, True, (requirement(10),)))
    store.reconcile(implementation_classification(REPO, 11, "owned-child", 0, True, (), family_parent_number=10))
    store._connection.execute("""CREATE TRIGGER fail_closed_family_cleanup
        BEFORE DELETE ON issue_lane_arrivals
        WHEN OLD.stage = 'implementation' AND OLD.family_parent_number = 10
        BEGIN SELECT RAISE(ABORT, 'injected closure persistence failure'); END""")

    with pytest.raises(sqlite3.IntegrityError, match="injected closure persistence failure"):
        store.revoke_closed_target(REPO, 10)

    assert store.get(REPO, REVIEW_STAGE, 10) is not None
    assert store.get(REPO, IMPLEMENTATION_STAGE, 11) is not None
    store._connection.execute("DROP TRIGGER fail_closed_family_cleanup")
    store.revoke_closed_target(REPO, 10)
    assert store.get(REPO, REVIEW_STAGE, 10) is None
    assert store.get(REPO, IMPLEMENTATION_STAGE, 11) is None


def test_closed_snapshot_revokes_local_eligibility_before_relationship_failure(tmp_path, monkeypatch):
    config = AutomationConfig(repo_name=REPO)
    engine, _github = _routing_engine(tmp_path, monkeypatch, {}, [], config)
    engine.issue_stage_routing.reconcile(review_classification(REPO, 11, "old-review", 0, True, (requirement(11),)))
    engine.issue_stage_routing.reconcile(implementation_classification(REPO, 11, "old-implementation", 0, True, ()))
    engine.issue_stage_routing.reconcile(implementation_classification(REPO, 12, "owned-by-closed-parent", 0, True, (), family_parent_number=11))
    relationship_error = RuntimeError("Parent-Issue declaration conflicts with native parent")
    monkeypatch.setattr(engine, "_reconcile_validation_snapshot", MagicMock(side_effect=relationship_error))

    with pytest.raises(RuntimeError, match="conflicts with native parent"):
        engine._route_issue_stages_authoritatively(REPO, 11, {"number": 11, "state": "closed"})

    assert engine.issue_stage_routing.get(REPO, REVIEW_STAGE, 11) is None
    assert engine.issue_stage_routing.get(REPO, IMPLEMENTATION_STAGE, 11) is None
    assert engine.issue_stage_routing.get(REPO, IMPLEMENTATION_STAGE, 12) is None
    authority, _request_id, state = engine._get_specification_validator(REPO).reruns.authority(ReviewSubject(REPO, "individual", 11))
    assert authority == 1
    assert state == "deferred"


def test_strict_closed_candidate_revokes_before_author_allowlist_shortcut(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(tmp_path / "routing.sqlite3"))
    github = MagicMock()
    snapshot = {"id": 110, "number": 11, "title": "Closed", "body": "", "state": "closed", "labels": []}
    github.get_issue_dispatch_snapshot_strict.return_value = snapshot
    github.get_issue_details.return_value = dict(snapshot)
    engine = AutomationEngine(github, AutomationConfig(repo_name=REPO))
    monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda _issue: False)
    engine.issue_stage_routing.reconcile(implementation_classification(REPO, 11, "old", 0, True, ()))

    assert engine._create_candidate_from_single(REPO, "issue", 11, propagate_errors=True) is None

    assert engine.issue_stage_routing.get(REPO, IMPLEMENTATION_STAGE, 11) is None
    assert engine._get_specification_validator(REPO).reruns.authority(ReviewSubject(REPO, "individual", 11))[2] == "deferred"


def test_family_generation_changes_for_contract_policy_and_membership_not_verdict():
    parent = contract(10, role="parent")
    children = (contract(11, role="child"), contract(12, role="child"))
    evidence = (requirement(10, category="decomposition"), requirement(11), requirement(12))
    generation = family_review_generation(REPO, parent, children, evidence)

    terminal = tuple(ReviewRequirement(item.category, item.subject_number, item.identity_key, "READY") for item in evidence)
    assert family_review_generation(REPO, parent, children, terminal) == generation
    assert family_review_generation(REPO, parent, children[:1], evidence[:2]) != generation
    assert family_review_generation(REPO, parent, (contract(11, "edited", "child"), children[1]), evidence) != generation
    changed_policy = (*evidence[:-1], ReviewRequirement("individual", 12, "new-policy"))
    assert family_review_generation(REPO, parent, children, changed_policy) != generation


def test_semantic_ineligibility_renews_arrival_but_operational_retry_does_not(tmp_path):
    store = IssueStageRoutingStore(tmp_path / "routing.sqlite3")
    evidence = (requirement(1),)
    classification = review_classification(REPO, 1, "generation", 0, True, evidence)
    first = store.reconcile(classification)
    assert first is not None and store.begin(first)
    assert store.defer(first)
    assert store.pending(REPO, REVIEW_STAGE)[0].arrival == first.arrival

    assert store.reconcile(review_classification(REPO, 1, "generation", 0, False, evidence)) is None
    restored = store.reconcile(classification)
    assert restored is not None
    assert restored.arrival > first.arrival


def test_supersession_and_lane_fifo_priority_are_durable_across_restart(tmp_path):
    path = tmp_path / "routing.sqlite3"
    store = IssueStageRoutingStore(path)
    evidence = (requirement(1),)
    old = store.reconcile(review_classification(REPO, 1, "old", 0, True, evidence))
    equal = store.reconcile(review_classification(REPO, 2, "equal", 0, True, evidence))
    urgent = store.reconcile(review_classification(REPO, 3, "urgent", 3, True, evidence))
    assert old is not None and equal is not None and urgent is not None
    assert [item.target_number for item in store.pending(REPO, REVIEW_STAGE)] == [3, 1, 2]

    replacement = store.reconcile(review_classification(REPO, 1, "new", 0, True, evidence))
    assert replacement is not None and replacement.arrival > equal.arrival
    restarted = IssueStageRoutingStore(path)
    assert [(item.target_number, item.generation) for item in restarted.pending(REPO, REVIEW_STAGE)] == [(3, "urgent"), (2, "equal"), (1, "new")]


def test_implementation_requires_all_ready_and_owned_generation_never_restarts(tmp_path):
    path = tmp_path / "routing.sqlite3"
    store = IssueStageRoutingStore(path)
    target = contract(12, role="child")
    generation = implementation_generation(target, (contract(10, role="parent").key, contract(11, role="child").key, target.key))
    incomplete = (requirement(11, "READY"), requirement(12, "BLOCKED"), requirement(10, "READY", category="decomposition"))
    assert store.reconcile(implementation_classification(REPO, 12, generation, 0, True, incomplete)) is None

    ready = tuple(ReviewRequirement(item.category, item.subject_number, item.identity_key, "READY") for item in incomplete)
    item = store.reconcile(implementation_classification(REPO, 12, generation, 3, True, ready))
    assert item is not None and store.begin(item)
    assert store.mark_implementation_owned(item, now=50)
    assert store.is_implementation_owned(REPO, 12, generation)

    restarted = IssueStageRoutingStore(path)
    restarted.recover(REPO)
    assert restarted.reconcile(implementation_classification(REPO, 12, generation, 7, True, ready)) is None
    changed = implementation_generation(contract(12, "edited", "child"), (contract(10, role="parent").key,))
    assert restarted.reconcile(implementation_classification(REPO, 12, changed, 0, True, ready)) is not None


def test_crash_before_owned_start_retries_same_arrival(tmp_path):
    path = tmp_path / "routing.sqlite3"
    store = IssueStageRoutingStore(path)
    ready = (requirement(1, "READY"),)
    item = store.reconcile(implementation_classification(REPO, 1, "generation", 0, True, ready))
    assert item is not None and store.begin(item)

    restarted = IssueStageRoutingStore(path)
    restarted.recover(REPO)
    recovered = restarted.pending(REPO, IMPLEMENTATION_STAGE)
    assert len(recovered) == 1
    assert recovered[0].arrival == item.arrival
    assert recovered[0].generation == item.generation


def test_priority_contract_and_review_versus_child_sources():
    assert issue_priority(["urgent"]) == 3
    assert issue_priority(["urgent", "deprecation"]) == 7
    assert issue_priority(["implementation-ready"]) == 0
    family_priority = max(issue_priority([]), issue_priority(["urgent"]), issue_priority([]))
    child_priority = issue_priority([])
    assert (family_priority, child_priority) == (3, 0)


def test_schema_upgrade_discards_unattributable_implementation_rows(tmp_path):
    path = tmp_path / "routing.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE issue_lane_arrivals (
            arrival INTEGER PRIMARY KEY AUTOINCREMENT, repository TEXT NOT NULL,
            stage TEXT NOT NULL, target_number INTEGER NOT NULL,
            generation TEXT NOT NULL, priority INTEGER NOT NULL,
            state TEXT NOT NULL, remaining_json TEXT NOT NULL,
            created_at REAL NOT NULL, UNIQUE(repository, stage, target_number)
        );
        INSERT INTO issue_lane_arrivals(repository,stage,target_number,generation,priority,state,remaining_json,created_at)
        VALUES ('owner/repo','review',10,'review-g',0,'pending','[]',1),
               ('owner/repo','implementation',12,'old-family-g',0,'pending','[]',1);
        """)
    connection.commit()
    connection.close()

    upgraded = IssueStageRoutingStore(path)
    assert [item.target_number for item in upgraded.pending(REPO, REVIEW_STAGE)] == [10]
    assert upgraded.pending(REPO, IMPLEMENTATION_STAGE) == ()


@pytest.mark.asyncio
async def test_invalidation_and_startup_recovery_route_authoritative_standalone_decision(tmp_path, monkeypatch):
    """Exercise GitHub authority -> invalidation worker -> durable stage lanes."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(tmp_path / "routing.sqlite3"))
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    snapshot = {
        "id": 101,
        "number": 1,
        "title": "Standalone",
        "body": "## Objective\n\nShip it.\n\n## Requirements\n\nREQ-001: Ship it.",
        "state": "open",
        "created_at": created_at,
        "labels": [{"name": "implementation-ready"}, {"name": "urgent"}],
        "user": {"id": 1},
    }
    github = MagicMock()
    github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, _number: dict(snapshot)
    github.get_issue_details.side_effect = lambda issue: dict(issue)
    github.get_parent_issue_details_strict.return_value = None
    github.get_direct_sub_issues_strict.return_value = []
    github.get_open_entities_strict.return_value = OpenGitHubEntities([OpenGitHubIssue(1, created_at)], [])
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = True
    engine = AutomationEngine(github, config)
    validator = SpecificationValidationLifecycle(REPO, "test/policy", tmp_path / "decisions.json")
    engine._specification_validators[REPO] = validator
    monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda _issue: True)
    monkeypatch.setattr(engine, "_validate_submitted_parent_generation_for_child", lambda *_args: None)
    monkeypatch.setattr(engine, "_process_single_candidate", lambda *_args, **_kwargs: CandidateProcessingResult(type="issue", number=1))

    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=3)
    review = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)
    assert len(review) == 1
    assert review[0].target_number == 1
    assert review[0].priority == 3
    assert engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE) == ()

    persist_individual_ready(validator, 1, snapshot["title"], snapshot["body"])
    first_review_arrival = review[0].arrival
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=3)
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    implementation = engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)
    assert len(implementation) == 1
    assert implementation[0].target_number == 1
    assert implementation[0].priority == 3
    assert implementation[0].arrival > first_review_arrival

    restarted_store = IssueStageRoutingStore(tmp_path / "routing.sqlite3")
    restarted_store.recover(REPO)
    recovered = restarted_store.pending(REPO, IMPLEMENTATION_STAGE)
    assert len(recovered) == 1
    assert recovered[0].arrival == implementation[0].arrival

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


def _routing_engine(tmp_path, monkeypatch, snapshots, children, config):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(tmp_path / "routing.sqlite3"))
    github = MagicMock()
    github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, number: dict(snapshots[number])
    github.get_issue_details.side_effect = lambda issue: dict(issue)
    github.get_parent_issue_details_strict.side_effect = lambda _repo, number: dict(snapshots[10]) if number in {11, 12} and snapshots[number].get("parent_issue_number") == 10 else None
    github.get_direct_sub_issues_strict.side_effect = lambda _repo, number: [{"number": child} for child in children] if number == 10 else []
    engine = AutomationEngine(github, config)
    monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda _issue: True)
    monkeypatch.setattr(engine, "_process_single_candidate", lambda *_args, **_kwargs: CandidateProcessingResult(type="issue", number=1))
    return engine, github


@pytest.mark.asyncio
async def test_family_error_remains_review_pending_through_real_validation_boundary(tmp_path, monkeypatch):
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    parent_body = "## Objective\n\nCoordinate delivery."
    child_body = "Parent-Issue: #10\n\n## Objective\n\nShip child.\n\n## Requirements\n\nREQ-001: Ship child."
    snapshots = {
        10: {"id": 100, "number": 10, "title": "P", "body": parent_body, "state": "open", "created_at": created_at, "labels": [{"name": "implementation-ready"}]},
        11: {"id": 110, "number": 11, "title": "A", "body": child_body, "state": "open", "created_at": created_at, "labels": [], "parent_issue_number": 10},
        12: {"id": 120, "number": 12, "title": "B", "body": child_body, "state": "open", "created_at": created_at, "labels": [], "parent_issue_number": 10},
    }
    children = [11, 12]
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = True
    engine, _github = _routing_engine(tmp_path, monkeypatch, snapshots, children, config)
    engine._decomposition_validators[REPO] = DecompositionValidationLifecycle(REPO, "policy", tmp_path / "decomposition.json", lambda *_args: DecompositionAnalysisResult("READY"))
    engine._specification_validators[REPO] = SpecificationValidationLifecycle(
        REPO,
        "policy",
        tmp_path / "individual.json",
        lambda manifest, _body: SpecificationAnalysisResult("ERROR") if manifest.issue_number == 12 else SpecificationAnalysisResult("READY"),
    )
    record_owner_submission(REPO, *snapshots.values(), store=engine._get_specification_validator(REPO).objective_store)
    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 11)
    await asyncio.wait_for(engine.queue.join(), timeout=5)

    pending = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)
    assert len(pending) == 1
    assert pending[0].target_number == 10
    validator = engine._specification_validators[REPO]
    relationship = engine._child_review_context(snapshots[10], [snapshots[11], snapshots[12]], 12)
    expected = validator.identity(12, "B", child_body, relationship).key
    assert pending[0].remaining_identity_keys == (expected,)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_parent_invalidation_removes_departed_child_implementation_generation(tmp_path, monkeypatch):
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    snapshots = {
        10: {"id": 100, "number": 10, "title": "P", "body": "", "state": "open", "created_at": created_at, "labels": [{"name": "implementation-ready"}]},
        11: {"id": 110, "number": 11, "title": "A", "body": "", "state": "open", "created_at": created_at, "labels": [], "parent_issue_number": 10},
        12: {"id": 120, "number": 12, "title": "B", "body": "", "state": "open", "created_at": created_at, "labels": [], "parent_issue_number": 10},
    }
    children = [11, 12]
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = False
    config.issue_decomposition_validation = False
    engine, _github = _routing_engine(tmp_path, monkeypatch, snapshots, children, config)
    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 10)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [11, 12]

    children.remove(12)
    snapshots[12].pop("parent_issue_number")
    await engine.invalidate_entity(REPO, "issue", 10)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [11]

    children.clear()
    snapshots[11].pop("parent_issue_number")
    await engine.invalidate_entity(REPO, "issue", 10)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [10]
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_startup_recovery_removes_closed_review_and_reopen_renews_arrival(tmp_path, monkeypatch):
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    snapshots = {
        1: {
            "id": 101,
            "number": 1,
            "title": "Standalone",
            "body": "Body",
            "state": "open",
            "created_at": created_at,
            "labels": [{"name": "implementation-ready"}],
        }
    }
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = False
    engine, github = _routing_engine(tmp_path, monkeypatch, snapshots, [], config)
    monkeypatch.setattr(engine, "_validate_submitted_parent_generation_for_child", lambda *_args: None)
    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    original = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)[0]

    snapshots[1]["state"] = "closed"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()

    snapshots[1]["state"] = "open"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([OpenGitHubIssue(1, created_at)], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    reopened = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)
    assert len(reopened) == 1
    assert reopened[0].generation == original.generation
    assert reopened[0].arrival > original.arrival
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_dependency_wait_reclassifies_edited_family_review_generation(tmp_path, monkeypatch):
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    base_body = "Parent-Issue: #10\n\n## Objective\n\nShip child.\n\n## Requirements\n\nREQ-001: Ship child."
    snapshots = {
        10: {"id": 100, "number": 10, "title": "P", "body": "## Objective\n\nCoordinate.", "state": "open", "created_at": created_at, "updated_at": "2026-01-01T00:00:00Z", "labels": [{"name": "implementation-ready"}]},
        11: {"id": 110, "number": 11, "title": "A", "body": base_body, "state": "open", "created_at": created_at, "updated_at": "2026-01-01T00:00:00Z", "labels": [], "parent_issue_number": 10},
        12: {"id": 120, "number": 12, "title": "B", "body": base_body, "state": "open", "created_at": created_at, "updated_at": "2026-01-01T00:00:00Z", "labels": [], "parent_issue_number": 10},
    }
    children = [11, 12]
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = True
    engine, _github = _routing_engine(tmp_path, monkeypatch, snapshots, children, config)
    monkeypatch.setattr(engine, "_validate_submitted_parent_generation_for_child", lambda *_args: None)
    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 12)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    original = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)[0]

    snapshots[12]["body"] = base_body.replace("## Objective", "Blocked-By: #11\n\n## Objective")
    snapshots[12]["updated_at"] = "2026-01-01T00:01:00Z"
    await engine.invalidate_entity(REPO, "issue", 12, event_type="issues", action="edited", issue_snapshot=snapshots[12])
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    changed = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)
    assert len(changed) == 1
    assert changed[0].generation != original.generation
    assert changed[0].arrival > original.arrival
    deferred = engine.invalidations.get_deferred(EntityIdentity(REPO, "issue", 12))
    assert deferred is not None
    assert deferred.reason == "cached_dependency_wait"
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_standalone_ready_from_ordinary_processing_immediately_hands_off(tmp_path, monkeypatch):
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    body = "## Objective\n\nShip.\n\n## Requirements\n\nREQ-001: Ship."
    snapshots = {
        1: {
            "id": 101,
            "number": 1,
            "title": "Standalone",
            "body": body,
            "state": "open",
            "created_at": created_at,
            "labels": [{"name": "implementation-ready"}],
            "user": {"id": 1},
        }
    }
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = False
    engine, github = _routing_engine(tmp_path, monkeypatch, snapshots, [], config)
    engine._process_single_candidate = AutomationEngine._process_single_candidate.__get__(engine)
    engine._specification_validators[REPO] = SpecificationValidationLifecycle(REPO, "policy", tmp_path / "ready.json", lambda *_args: SpecificationAnalysisResult("READY"))
    record_owner_submission(REPO, *snapshots.values(), store=engine._get_specification_validator(REPO).objective_store)
    engine.implementation_slots = ImplementationSlotRepository(REPO, 1, tmp_path / "slots.json")
    engine._process_single_candidate_reserved = MagicMock(return_value=CandidateProcessingResult(type="issue", number=1, success=True, actions=["stopped after admission"]))
    github.get_issue_comments_strict.return_value = []
    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)

    assert engine._specification_validators[REPO].store.get(engine._specification_validators[REPO].identity(1, "Standalone", body)).verdict == "READY"
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    # Real production admission (#2061) durably acquires ownership for this
    # Implementation generation as soon as it starts a local execution, which
    # removes the pending arrival and tombstones the generation instead of
    # leaving it pending forever; ``_process_single_candidate_reserved`` is
    # mocked only to skip the dispatch work itself.
    assert engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE) == ()
    expected_generation = implementation_generation(ContractIdentity(REPO, 1, 101, "Standalone", body, "standalone"))
    assert engine.issue_stage_routing.is_implementation_owned(REPO, 1, expected_generation)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_running_engine_retains_standalone_classification_across_provider_policy_change(tmp_path, monkeypatch):
    """Issue #2081, REQ-001/REQ-008: a backend-only change is not a new Review arrival."""
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    body = "## Objective\n\nShip.\n\n## Requirements\n\nREQ-001: Ship."
    snapshots = {
        1: {
            "id": 101,
            "number": 1,
            "title": "Standalone",
            "body": body,
            "state": "open",
            "created_at": created_at,
            "labels": [{"name": "implementation-ready"}],
            "user": {"id": 1},
        }
    }
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = False
    policy = {"value": "provider/model-a"}
    monkeypatch.setattr("auto_coder.automation_engine.configured_provider_identity", lambda: policy["value"])
    engine, _github = _routing_engine(tmp_path, monkeypatch, snapshots, [], config)
    validator_a = engine._get_specification_validator(REPO)
    identity_a = validator_a.identity(1, "Standalone", body)
    persist_individual_ready(validator_a, 1, "Standalone", body)

    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [1]

    # Execution routing (backend/model) is not semantic policy: the identity,
    # the engine's cached lifecycle, and the durable Implementation
    # classification must all remain unchanged, with no Review requeue.
    policy["value"] = "provider/model-b"
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    validator_b = engine._get_specification_validator(REPO)
    assert validator_b is validator_a
    assert validator_b.identity(1, "Standalone", body) == identity_a
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [1]

    policy["value"] = "provider/model-a"
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine._get_specification_validator(REPO).identity(1, "Standalone", body) == identity_a
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [1]
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_running_engine_retains_both_family_categories_across_policy_change(tmp_path, monkeypatch):
    """Issue #2081, REQ-001/REQ-008: a backend-only change re-reviews neither decomposition nor children."""
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    parent_body = "## Objective\n\nCoordinate delivery."
    child_body = "Parent-Issue: #10\n\n## Objective\n\nShip.\n\n## Requirements\n\nREQ-001: Ship."
    snapshots = {
        10: {"id": 100, "number": 10, "title": "P", "body": parent_body, "state": "open", "created_at": created_at, "labels": [{"name": "implementation-ready"}]},
        11: {"id": 110, "number": 11, "title": "A", "body": child_body, "state": "open", "created_at": created_at, "labels": [], "parent_issue_number": 10},
        12: {"id": 120, "number": 12, "title": "B", "body": child_body, "state": "open", "created_at": created_at, "labels": [], "parent_issue_number": 10},
    }
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = True
    policy = {"value": "provider/model-a"}
    monkeypatch.setattr("auto_coder.automation_engine.configured_provider_identity", lambda: policy["value"])
    engine, _github = _routing_engine(tmp_path, monkeypatch, snapshots, [11, 12], config)
    monkeypatch.setattr(engine, "_validate_submitted_parent_generation_for_child", lambda *_args: None)
    decomposition_a = engine._get_decomposition_validator(REPO)
    individual_a = engine._get_specification_validator(REPO)
    family = (snapshots[10], [snapshots[11], snapshots[12]])
    decomposition_identity_a = decomposition_a.identity(*family)
    decomposition_a.store.save(DecompositionDecision(decomposition_identity_a, "READY"))
    individual_identities_a = []
    for child in family[1]:
        relationship = engine._child_review_context(*family, child["number"])
        identity = individual_a.identity(child["number"], child["title"], child["body"], relationship)
        persist_individual_ready(individual_a, child["number"], child["title"], child["body"], relationship)
        individual_identities_a.append(identity)

    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 10)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert {item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)} == {11, 12}

    # Execution routing (backend/model) is not semantic policy: neither the
    # decomposition identity nor either child's individual identity changes,
    # the engine's cached lifecycles are retained, and nothing is requeued
    # into Review.
    policy["value"] = "provider/model-b"
    await engine.invalidate_entity(REPO, "issue", 10)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    decomposition_b = engine._get_decomposition_validator(REPO)
    individual_b = engine._get_specification_validator(REPO)
    assert decomposition_b is decomposition_a
    assert individual_b is individual_a
    assert decomposition_b.identity(*family) == decomposition_identity_a
    assert [individual_b.identity(child["number"], child["title"], child["body"], engine._child_review_context(*family, child["number"])) for child in family[1]] == individual_identities_a
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert {item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)} == {11, 12}

    policy["value"] = "provider/model-a"
    await engine.invalidate_entity(REPO, "issue", 10)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine._get_decomposition_validator(REPO).identity(*family) == decomposition_identity_a
    restored_individual = engine._get_specification_validator(REPO)
    assert [restored_individual.identity(child["number"], child["title"], child["body"], engine._child_review_context(*family, child["number"])) for child in family[1]] == individual_identities_a
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert {item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)} == {11, 12}
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_reopen_requires_current_authority_before_relabel_reuse(tmp_path, monkeypatch):
    """Closure revokes individual authority even when reopening preserves semantic identity."""
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    body = "## Objective\n\nShip.\n\n## Requirements\n\nREQ-001: Ship."
    snapshots = {
        1: {"id": 101, "number": 1, "title": "Standalone", "body": body, "state": "open", "created_at": created_at, "labels": [{"name": "implementation-ready"}]},
    }
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = False
    engine, github = _routing_engine(tmp_path, monkeypatch, snapshots, [], config)
    validator = engine._get_specification_validator(REPO)
    baseline_identity = validator.identity(1, "Standalone", body)
    persist_individual_ready(validator, 1, "Standalone", body)

    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [1]

    # Semantic identity excludes state, but observed closure durably revokes
    # the prior occurrence's authority. An identical reopen therefore queues
    # fresh review rather than resurrecting the old READY decision.
    snapshots[1]["state"] = "closed"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    snapshots[1]["state"] = "open"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([OpenGitHubIssue(1, created_at)], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine._get_specification_validator(REPO).identity(1, "Standalone", body) == baseline_identity
    pending = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)
    assert len(pending) == 1 and pending[0].target_number == 1
    assert engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE) == ()

    persist_individual_ready(validator, 1, "Standalone", body)
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [1]

    # Changing readiness/priority labels must not re-review it either.
    snapshots[1]["labels"] = [{"name": "implementation-ready"}, {"name": "priority-high"}]
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    assert engine._get_specification_validator(REPO).identity(1, "Standalone", body) == baseline_identity
    assert engine.issue_stage_routing.pending(REPO, REVIEW_STAGE) == ()
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE)] == [1]

    # An actual body/title edit does produce a different identity, through
    # the same production `identity()` method fed by the real snapshot.
    edited_identity = engine._get_specification_validator(REPO).identity(1, "Standalone", body + "\nEdited.")
    assert edited_identity != baseline_identity
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_late_preclosure_ready_is_rejected_after_same_content_reopen(tmp_path, monkeypatch):
    """REQ-004: stale reviewer authority cannot satisfy the reopened occurrence."""
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    body = "## Objective\n\nShip.\n\n## Requirements\n\nREQ-001: Ship."
    snapshots = {
        1: {
            "id": 101,
            "number": 1,
            "title": "Standalone",
            "body": body,
            "state": "open",
            "created_at": created_at,
            "labels": [{"name": "implementation-ready"}],
        },
    }
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = False
    engine, github = _routing_engine(tmp_path, monkeypatch, snapshots, [], config)
    validator = engine._get_specification_validator(REPO)
    subject = ReviewSubject(REPO, "individual", 1)
    preclosure_authority, preclosure_request, state = validator.reruns.authority(subject)
    assert (preclosure_authority, preclosure_request, state) == (0, None, "none")
    identity = validator.identity(1, "Standalone", body)
    late_ready = ValidationDecision(
        identity,
        "READY",
        evaluation_source="fresh",
        rerun_authority=preclosure_authority,
        rerun_request_id=preclosure_request,
    )

    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    snapshots[1]["state"] = "closed"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    snapshots[1]["state"] = "open"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([OpenGitHubIssue(1, created_at)], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)

    rejected = validator._settle_decision_checkpoint(late_ready)
    assert rejected.verdict == "ERROR"
    assert rejected.remediation_reason == "review occurrence was revoked by a newer explicit rerun"
    authority, _request_id, authority_state = validator.reruns.authority(subject)
    assert authority == 1 and authority_state == "deferred"
    pending = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)
    assert len(pending) == 1 and pending[0].target_number == 1
    assert engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE) == ()
    assert validator.store.get(identity) is None

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_second_closed_period_revokes_review_started_after_first_reopen(tmp_path, monkeypatch):
    """REQ-004: each open-to-closed transition advances review authority."""
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    body = "## Objective\n\nShip.\n\n## Requirements\n\nREQ-001: Ship."
    snapshots = {
        1: {"id": 101, "number": 1, "title": "Standalone", "body": body, "state": "open", "created_at": created_at, "labels": [{"name": "implementation-ready"}]},
    }
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = False
    engine, github = _routing_engine(tmp_path, monkeypatch, snapshots, [], config)
    validator = engine._get_specification_validator(REPO)
    subject = ReviewSubject(REPO, "individual", 1)
    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))

    await engine.invalidate_entity(REPO, "issue", 1)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    snapshots[1]["state"] = "closed"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    snapshots[1]["state"] = "open"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([OpenGitHubIssue(1, created_at)], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    authority, request_id, state = validator.reruns.authority(subject)
    assert authority == 1 and state == "deferred"
    late_ready = ValidationDecision(
        validator.identity(1, "Standalone", body),
        "READY",
        evaluation_source="fresh",
        rerun_authority=authority,
        rerun_request_id=request_id,
    )

    snapshots[1]["state"] = "closed"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    snapshots[1]["state"] = "open"
    github.get_open_entities_strict.return_value = OpenGitHubEntities([OpenGitHubIssue(1, created_at)], [])
    await engine._reconcile_open_github_entities(REPO)
    await asyncio.wait_for(engine.queue.join(), timeout=5)

    rejected = validator._settle_decision_checkpoint(late_ready)
    assert rejected.verdict == "ERROR"
    assert rejected.remediation_reason == "review occurrence was revoked by a newer explicit rerun"
    current_authority, _request_id, current_state = validator.reruns.authority(subject)
    assert current_authority == 2 and current_state == "deferred"
    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)] == [1]
    assert engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE) == ()

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_worker_closed_read_serializes_with_newer_open_refresh(tmp_path, monkeypatch):
    """REQ-004: a worker's strict closed read and effects precede open refresh."""
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    body = "## Objective\n\nShip.\n\n## Requirements\n\nREQ-001: Ship."
    closed = {"id": 101, "number": 1, "title": "Standalone", "body": body, "state": "closed", "created_at": created_at, "labels": []}
    reopened = {**closed, "state": "open", "labels": [{"name": "implementation-ready"}]}
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = False
    engine, github = _routing_engine(tmp_path, monkeypatch, {1: closed}, [], config)
    closed_read = threading.Event()
    open_read = threading.Event()
    release_worker = threading.Event()

    def strict_snapshot(_repo, _number):
        if not release_worker.is_set():
            return dict(closed)
        open_read.set()
        return dict(reopened)

    def issue_details(snapshot):
        if snapshot["state"] == "closed":
            closed_read.set()
            assert release_worker.wait(3)
        return dict(snapshot)

    github.get_issue_dispatch_snapshot_strict.side_effect = strict_snapshot
    github.get_issue_details.side_effect = issue_details
    worker = asyncio.create_task(engine._worker_loop(REPO, 0, "issue"))
    await engine.invalidate_entity(REPO, "issue", 1)
    assert await asyncio.to_thread(closed_read.wait, 3)
    refresh = asyncio.create_task(asyncio.to_thread(engine._refresh_issue_stage_routing, REPO, 1))
    await asyncio.sleep(0.05)
    assert not open_read.is_set()
    release_worker.set()
    await asyncio.wait_for(engine.queue.join(), timeout=5)
    await asyncio.wait_for(refresh, timeout=5)

    assert [item.target_number for item in engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)] == [1]
    assert engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE) == ()
    authority, _request_id, state = engine._get_specification_validator(REPO).reruns.authority(ReviewSubject(REPO, "individual", 1))
    assert authority == 1 and state == "deferred"
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


def test_overlapping_closed_and_reopened_refreshes_serialize_at_effect_boundary(tmp_path, monkeypatch):
    """REQ-004: a newer open refresh waits for and then supersedes closure."""
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    body = "## Objective\n\nShip.\n\n## Requirements\n\nREQ-001: Ship."
    snapshots = [{"id": 101, "number": 1, "title": "Standalone", "body": body, "state": "closed", "created_at": created_at, "labels": []}, {"id": 101, "number": 1, "title": "Standalone", "body": body, "state": "open", "created_at": created_at, "labels": [{"name": "implementation-ready"}]}]
    config = AutomationConfig(repo_name=REPO)
    config.issue_specification_validation = True
    config.issue_decomposition_validation = False
    engine, github = _routing_engine(tmp_path, monkeypatch, {}, [], config)
    first_fetched = threading.Event()
    release_closed = threading.Event()
    fetch_count = 0
    fetch_guard = threading.Lock()

    def strict_snapshot(_repo, _number):
        nonlocal fetch_count
        with fetch_guard:
            index = fetch_count
            fetch_count += 1
        if index == 0:
            first_fetched.set()
            assert release_closed.wait(3)
        return dict(snapshots[index])

    github.get_issue_dispatch_snapshot_strict.side_effect = strict_snapshot
    closed = threading.Thread(target=engine._refresh_issue_stage_routing, args=(REPO, 1))
    reopened = threading.Thread(target=engine._refresh_issue_stage_routing, args=(REPO, 1))
    closed.start()
    assert first_fetched.wait(3)
    reopened.start()
    assert fetch_count == 1
    release_closed.set()
    closed.join(3)
    reopened.join(3)
    assert not closed.is_alive() and not reopened.is_alive()
    assert fetch_count == 2

    pending = engine.issue_stage_routing.pending(REPO, REVIEW_STAGE)
    assert len(pending) == 1 and pending[0].target_number == 1
    assert engine.issue_stage_routing.pending(REPO, IMPLEMENTATION_STAGE) == ()
    subject = ReviewSubject(REPO, "individual", 1)
    authority, _request_id, state = engine._get_specification_validator(REPO).reruns.authority(subject)
    assert authority == 1 and state == "deferred"
