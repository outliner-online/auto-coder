"""Negative intake acceleration must not gate ordinary durable webhook custody."""

import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from sqlite3 import OperationalError

from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import ClaimedInvalidation, EntityIdentity
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.managed_family import ManagedFamilyStore
from auto_coder.managed_issue_intake import NON_HUMAN_DENIAL, ManagedIssueIntake
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.webhook_server import process_github_payload
from tests.test_native_bot_intake import HUMAN, add_issue, cycle, run_inline, scenario
from tests.test_specification_work_state import PRODUCT


def deny_cleanup(*args, **kwargs):
    raise OperationalError("database is locked (optional Bot-denial cleanup)")


def test_optional_denial_failure_does_not_prevent_real_human_webhook_custody(monkeypatch, scenario):
    env = scenario
    add_issue(env, 8)
    writes = []
    original = env.engine.invalidations.invalidate_with_transition

    def record_write(*args, **kwargs):
        transition = original(*args, **kwargs)
        writes.append(transition)
        return transition

    async def leave_row_unclaimed(*args):
        pass

    monkeypatch.setattr(ManagedIssueIntake, "invalidate", deny_cleanup)
    monkeypatch.setattr(env.engine.invalidations, "invalidate_with_transition", record_write)
    monkeypatch.setattr(env.engine, "_enqueue_pending_invalidations", leave_row_unclaimed)
    result = run_inline(process_github_payload("issues", {"action": "edited", "issue": deepcopy(env.github.issues[8])}, env.engine, PRODUCT, delivery_id="real-human-edit", authenticated_delivery=True))
    assert result is None
    assert len(writes) == 1 and writes[0].accepted
    claim = env.engine.invalidations.claim(PRODUCT)
    assert claim is not None and claim.identity == EntityIdentity(PRODUCT, "issue", 8)
    assert env.engine.invalidations.begin_processing(claim)
    cycle(env, 8)
    assert ManagedFamilyStore().for_issue(PRODUCT, 8) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    assert not env.engine.invalidations.complete(claim)


def test_native_webhook_fences_old_denial_after_restart_with_stale_collector_and_failed_cleanup(monkeypatch, scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    stale_collector = env.github.get_open_issues_json(PRODUCT)
    with WorkStateStore()._transaction() as db:
        original_denial = tuple(db.execute("SELECT * FROM specification_intake_denials").fetchone())
    monkeypatch.setattr(ManagedIssueIntake, "invalidate", deny_cleanup)
    env.github.issues[7]["user"] = deepcopy(HUMAN)
    run_inline(process_github_payload("issues", {"action": "edited", "issue": deepcopy(env.github.issues[7])}, env.engine, PRODUCT, delivery_id="changed-native-author", authenticated_delivery=True))
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    # The old denial survives failed cleanup; the existing durable native
    # delivery, rather than an in-memory flag or collector hint, must fence it.
    with WorkStateStore()._transaction() as db:
        assert tuple(db.execute("SELECT * FROM specification_intake_denials").fetchone()) == original_denial
    env.engine = AutomationEngine(env.github, env.config)
    env.engine.invalidations.recover(PRODUCT)
    monkeypatch.setattr(env.github, "get_open_issues_json", lambda *_: deepcopy(stale_collector))
    outcome = cycle(env)
    assert outcome.target_reason != NON_HUMAN_DENIAL
    assert env.github.reads.count(7) > 1
    assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    # The normal adapter can still reclaim and acknowledge the durable row.
    run_inline(env.engine._enqueue_pending_invalidations(PRODUCT))
    candidate = env.engine.queue.get_nowait()
    claim = ClaimedInvalidation(EntityIdentity(PRODUCT, "issue", 7), candidate.invalidation_generation, candidate.urgent_admission)
    assert env.engine.invalidations.begin_processing(claim)
    result = env.engine._process_single_candidate_unified(PRODUCT, candidate, env.config)
    assert result.target_reason != NON_HUMAN_DENIAL
    stages = [event for event in get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=7).events if event.stage_id == "issue.specification-intake"]
    assert stages[-1].outcome == Outcome.DEFERRED.value
    assert stages[-1].facts["reason"] == result.target_reason
    assert not env.engine.invalidations.complete(claim)
    assert env.engine.invalidations.pending_count(PRODUCT) == 0
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}


def test_scoped_delivery_fence_survives_coalescing_completion_and_restart(scenario):
    env = scenario
    queue = env.engine.invalidations
    target = EntityIdentity(PRODUCT, "issue", 7)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert queue.issue_change_revision(target) == 0
    queue.invalidate(target, "same-source-poll", "specification-intake", "observed")
    queue.invalidate(EntityIdentity(PRODUCT, "issue", 8), "another-issue", "issues", "edited")
    queue.invalidate(EntityIdentity(PRODUCT, "pr", 7), "same-number-pr", "issue_comment", "created")
    assert queue.issue_change_revision(target) == 0
    queue.invalidate(target, "native-edit-1", "issues", "edited")
    assert queue.issue_change_revision(target) == 1
    assert not queue.invalidate(target, "native-edit-1", "issues", "edited")
    assert queue.issue_change_revision(target) == 1
    queue.invalidate(target, "native-edit-2", "issue_comment", "created")
    claim = queue.claim(PRODUCT)
    assert claim.identity == target and claim.generation == 1  # Both edits coalesced.
    assert queue.issue_change_revision(target) == 2
    assert queue.begin_processing(claim)
    assert not queue.complete(claim)
    assert queue.issue_change_revision(target) == 2
    env.engine = AutomationEngine(env.github, env.config)
    assert env.engine.invalidations.issue_change_revision(target) == 2
    # Even after the pending row is gone, the old denial remains fenced.
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}
    assert env.github.native_lists == []


def test_claim_without_delivery_id_forces_fresh_native_intake_after_restart(monkeypatch, scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    stale = deepcopy(env.github.issues[7])
    monkeypatch.setattr(ManagedIssueIntake, "invalidate", deny_cleanup)
    env.github.issues[7]["user"] = deepcopy(HUMAN)
    run_inline(process_github_payload("issues", {"action": "edited", "issue": deepcopy(env.github.issues[7])}, env.engine, PRODUCT, authenticated_delivery=True))
    env.engine = AutomationEngine(env.github, env.config)
    env.engine.invalidations.recover(PRODUCT)
    run_inline(env.engine._enqueue_pending_invalidations(PRODUCT))
    candidate = env.engine.queue.get_nowait()
    assert candidate.invalidation_generation == 1
    claim = ClaimedInvalidation(EntityIdentity(PRODUCT, "issue", 7), candidate.invalidation_generation, candidate.urgent_admission)
    assert env.engine.invalidations.begin_processing(claim)
    candidate.data = stale  # Even an old complete snapshot cannot override the fresh claim.
    result = env.engine._process_single_candidate_unified(PRODUCT, candidate, env.config)
    assert result.target_reason != NON_HUMAN_DENIAL
    assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
    assert not env.engine.invalidations.complete(claim)
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    assert env.github.native_lists == []


def test_unavailable_reuse_fence_loses_acceleration_not_human_admission(monkeypatch, scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    stale_collector = env.github.get_open_issues_json(PRODUCT)
    env.github.issues[7]["user"] = deepcopy(HUMAN)
    monkeypatch.setattr(env.github, "get_open_issues_json", lambda *_: deepcopy(stale_collector))
    monkeypatch.setattr(env.engine.invalidations, "issue_change_revision", deny_cleanup)
    outcome = cycle(env)
    assert outcome.target_reason != NON_HUMAN_DENIAL
    assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    assert env.github.native_lists == []


def test_failed_optional_denial_insert_keeps_completed_native_bot_refusal(monkeypatch, scenario):
    env = scenario
    transaction = WorkStateStore._transaction

    @contextmanager
    def deny_negative_insert(store, **options):
        with transaction(store, **options) as db:

            def authorize(action, table, column, database, trigger):
                return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_INSERT and table == "specification_intake_denials" else sqlite3.SQLITE_OK

            db.set_authorizer(authorize)
            yield db

    monkeypatch.setattr(WorkStateStore, "_transaction", deny_negative_insert)
    for _ in range(2):
        result = cycle(env)
        assert result.target_outcome.value == "blocked"
        assert result.target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]  # Lost acceleration, still a completed denial.
    assert env.github.native_lists == []
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}
    with WorkStateStore()._transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM specification_intake_denials").fetchone()[0] == 0
