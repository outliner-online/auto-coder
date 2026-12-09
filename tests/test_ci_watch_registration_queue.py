"""Native PR registration uses real isolated SQLite and controlled CI boundaries."""

import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from auto_coder import pr_processor as pr
from auto_coder.automation_config import AutomationConfig, PRProcessingOutcome
from auto_coder.entity_invalidation import DurableInvalidationQueue
from tests.ci_observation_fakes import authoritative_ci_status

REPO = "owner/repo"
HEAD = "a" * 40
OLD = "b" * 40


@pytest.fixture
def registration(tmp_path, monkeypatch):
    path = tmp_path / "configured.sqlite3"
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(path))
    sql = []
    connect = sqlite3.connect

    def traced(database, *args, **kwargs):
        kwargs["timeout"] = 0.02
        connection = connect(database, *args, **kwargs)
        if str(database) == str(path):
            connection.set_trace_callback(sql.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    queue = DurableInvalidationQueue(path)
    queue.ensure_ci_watch(REPO, 7, OLD, now=100)
    queue.ensure_ci_watch(REPO, 7, HEAD, now=200)
    queue.ensure_ci_watch(REPO, 8, OLD, now=300)
    queue.ensure_ci_watch("other/repo", 7, OLD, now=400)
    client = MagicMock()
    client.get_pr_review_threads_strict.return_value = []
    monkeypatch.setattr(pr, "_require_pr_automation", MagicMock())
    monkeypatch.setattr(pr, "evaluate_retired_jules_ingress", lambda *a: SimpleNamespace(allow_ordinary_processing=True))
    monkeypatch.setattr(pr, "_reject_unsafe_codex_cloud_pr", lambda *a, **k: SimpleNamespace(metadata_error=None, closed=False, authoritative_pr_data=None, actions=[]))
    for name in ("_record_non_jules_pr_attribution", "_link_codex_cloud_pr_to_issue", "_link_supported_provider_pr_to_issue"):
        monkeypatch.setattr(pr, name, lambda *a: None)
    monkeypatch.setattr(pr, "_close_empty_pr", lambda *a: SimpleNamespace(closed=False))
    labels = MagicMock()
    labels.__enter__.return_value = labels
    monkeypatch.setattr(pr, "LabelManager", lambda *a, **k: labels)
    monkeypatch.setattr(pr, "_is_pr_review_thread_gate_enabled", lambda *a: False)
    monkeypatch.setattr(pr, "_apply_review_adjudication_effects", lambda *a: ([], False))
    monkeypatch.setattr(pr, "check_github_actions_and_exit_if_in_progress", MagicMock())
    monkeypatch.setattr(pr, "_get_mergeable_state", lambda *a: {"mergeable": True, "merge_state_status": "CLEAN"})
    ci = MagicMock(side_effect=authoritative_ci_status(success=False, ids=[1], in_progress=True))
    monkeypatch.setattr(pr, "_check_github_actions_status", ci)
    stages = MagicMock(wraps=pr._record_pr_stage)
    monkeypatch.setattr(pr, "_record_pr_stage", stages)
    merge = MagicMock(side_effect=AssertionError("merge must not run"))
    monkeypatch.setattr(pr, "_merge_pr", merge)
    data = {"number": 7, "head": {"sha": HEAD, "ref": "feature"}, "labels": [], "body": ""}

    def run():
        return pr.process_pull_request(client, AutomationConfig(), REPO, data, ci_watch_queue=queue)

    sql.clear()
    yield SimpleNamespace(path=path, queue=queue, sql=sql, run=run, ci=ci, merge=merge, client=client, stages=stages)
    queue._connection.close()


def test_native_reevaluation_does_not_replay_startup(registration):
    case = registration
    for _ in range(2):
        result = case.run()
        assert result.error is None
        assert result.outcome is PRProcessingOutcome.DEFERRED
        assert any("checks are still in progress" in action for action in result.actions_taken)
    recovery = [s for s in case.sql if "BEGIN IMMEDIATE" in s or "WITH ranked AS" in s]
    print("REGISTRATION RECOVERY SQL:", recovery)
    assert recovery == []
    assert not any("CREATE TABLE" in s or "PRAGMA journal_mode" in s for s in case.sql)
    assert case.queue._connection.execute("SELECT repository, pr_number, head_sha, active, next_reconcile_at FROM ci_watches ORDER BY repository, pr_number, head_sha").fetchall() == [("other/repo", 7, OLD, 1, 400), (REPO, 7, HEAD, 1, 200), (REPO, 7, OLD, 0, 100), (REPO, 8, OLD, 1, 300)]
    assert sum("UPDATE ci_watches SET active = 0" in s for s in case.sql) == 2
    assert sum("INSERT INTO ci_watches" in s for s in case.sql) == 2
    case.merge.assert_not_called()


@pytest.mark.parametrize("write", ["retire", "ensure", "dispatch"])
@pytest.mark.parametrize("ci_success", [False, True])
def test_target_write_busy_defers_before_effects(registration, monkeypatch, write, ci_success):
    case = registration
    case.ci.side_effect = authoritative_ci_status(success=ci_success, ids=[1], in_progress=not ci_success)
    holder = sqlite3.connect(case.path)
    original = case.queue.ensure_ci_watch
    if write == "retire":
        holder.execute("BEGIN IMMEDIATE")
    else:

        def ensure(repository, number, head, workflow="", **kwargs):
            if (write == "ensure" and workflow == "") or (write == "dispatch" and workflow == "ci.yml"):
                holder.execute("BEGIN IMMEDIATE")
            return original(repository, number, head, workflow, **kwargs)

        monkeypatch.setattr(case.queue, "ensure_ci_watch", ensure)
    dispatch = configure_dispatch(case, monkeypatch) if write == "dispatch" else MagicMock()
    try:
        result = case.run()
        print("BUSY TARGET SQL:", [s for s in case.sql if "ci_watches" in s])
        assert result.outcome is PRProcessingOutcome.DEFERRED
        assert any("durable CI watch unavailable" in a for a in result.actions_taken)
        assert not any("WITH ranked AS" in s for s in case.sql)
        assert any("UPDATE ci_watches SET active = 0" in s for s in case.sql)
        if write != "retire":
            assert any("INSERT INTO ci_watches" in s for s in case.sql)
        expected_stage = "pr.manual-ci-dispatch" if write == "dispatch" else "pr.ci-watch-registration"
        events = [call.args for call in case.stages.call_args_list if call.args[1] == expected_stage]
        assert len(events) == 1
        assert events[0][3] is pr.Outcome.DEFERRED
        assert events[0][4]["reason"] == "database is locked"
        dispatch.assert_not_called()
        case.merge.assert_not_called()
    finally:
        holder.rollback()
        holder.close()


def configure_dispatch(case, monkeypatch):
    from auto_coder.dispatch_claim_store import DispatchClaimStore, DispatchOutcome
    from auto_coder.pr_progress_policy import ProgressRoute, PRProgressDecision
    from auto_coder.util import github_action

    # The normal policy currently waits on known-empty CI. Exercise the retained
    # explicit-dispatch executor when selected, keeping its claim/watch/send gates.
    select = pr.select_pr_progress

    def route(inputs):
        decision = select(inputs)
        if inputs.ci is not None:
            return PRProgressDecision(ProgressRoute.DISPATCH_CI, "controlled explicit dispatch", decision.ci_state)
        return decision

    monkeypatch.setattr(pr, "select_pr_progress", route)
    store = DispatchClaimStore(case.path.parent / "claims.sqlite3")
    monkeypatch.setattr(pr, "get_dispatch_claim_store", lambda: store)
    monkeypatch.setattr(pr, "_pr_automation_decision", lambda *a: SimpleNamespace(allowed=True))

    def send(*args, new_effect_guard):
        assert new_effect_guard().allowed
        assert case.queue._connection.execute("SELECT active FROM ci_watches WHERE repository=? AND pr_number=7 AND head_sha=? AND workflow_id='ci.yml'", (REPO, HEAD)).fetchone() == (1,)
        return github_action.WorkflowDispatchResult(DispatchOutcome.ACCEPTED)

    dispatch = MagicMock(side_effect=send)
    monkeypatch.setattr(github_action, "trigger_workflow_dispatch", dispatch)
    return dispatch


def test_explicit_dispatch_reuses_queue_and_persists_exact_workflow(registration, monkeypatch):
    case = registration
    dispatch = configure_dispatch(case, monkeypatch)
    result = case.run()
    assert result.error is None
    assert "Triggered ci.yml for PR #7" in result.actions_taken
    dispatch.assert_called_once()
    assert not any("BEGIN IMMEDIATE" in s or "WITH ranked AS" in s or "CREATE TABLE" in s for s in case.sql)
    assert sum("INSERT INTO ci_watches" in s for s in case.sql) == 2
    case.merge.assert_not_called()


def test_initialized_queue_identity_wins_over_changed_environment(registration, monkeypatch):
    case = registration
    different = case.path.parent / "not-the-engine.sqlite3"
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(different))
    result = case.run()
    assert result.error is None
    assert any("checks are still in progress" in a for a in result.actions_taken)
    assert not different.exists()
    assert case.queue._connection.execute("SELECT active FROM ci_watches WHERE repository=? AND pr_number=7 AND head_sha=?", (REPO, OLD)).fetchone() == (0,)


def test_repository_mismatch_fails_closed(registration):
    case = registration
    with pr._pr_ci_watch_scope("foreign/repo", case.queue):
        from auto_coder.automation_config import ProcessedPRResult

        status = ProcessedPRResult(pr_data={"number": 7})
        actions = pr._handle_pr_merge(case.client, REPO, {"number": 7, "head": {"sha": HEAD}}, AutomationConfig(), {}, status)
    assert status.outcome is PRProcessingOutcome.DEFERRED
    assert any("durable CI watch unavailable" in a for a in actions)
    assert case.sql == []
    case.merge.assert_not_called()


def test_standalone_initializes_configured_queue_and_recovers_legacy(registration):
    from auto_coder.entity_invalidation import CIWebhookDelivery

    case = registration
    assert case.queue.accept_ci_delivery(CIWebhookDelivery(REPO, "legacy", "check_run", "completed", (), HEAD), now=10)
    with case.queue._connection:
        case.queue._connection.execute("UPDATE ci_webhook_deliveries SET correlation_pending=0")
        case.queue._connection.execute("UPDATE ci_correlations SET eligible_at=900")
    case.sql.clear()
    result = pr.process_pull_request(case.client, AutomationConfig(), REPO, {"number": 7, "head": {"sha": HEAD, "ref": "feature"}, "labels": []})
    assert result.error is None
    assert result.outcome is PRProcessingOutcome.DEFERRED
    assert sum(s == "BEGIN IMMEDIATE" for s in case.sql) == 1
    assert sum("WITH ranked AS" in s for s in case.sql) == 1
    assert case.queue._connection.execute("SELECT delivery_id, correlation_pending FROM ci_webhook_deliveries").fetchall() == [("legacy", 1)]
    assert case.queue._connection.execute("SELECT observation_epoch, eligible_at FROM ci_correlations").fetchone() == (1, 900)
    assert case.queue._connection.execute("SELECT not_before FROM ci_correlation_schedule").fetchone() == (900,)


@pytest.mark.parametrize("current", ["absent", "inactive"])
def test_exact_current_watch_is_really_created_or_reactivated(registration, current):
    case = registration
    with case.queue._connection:
        if current == "absent":
            case.queue._connection.execute("DELETE FROM ci_watches WHERE repository=? AND pr_number=7 AND head_sha=?", (REPO, HEAD))
        else:
            case.queue.retire_ci_watches(REPO, 7)
    case.sql.clear()
    result = case.run()
    assert result.error is None
    assert case.queue._connection.execute("SELECT head_sha, active FROM ci_watches WHERE repository=? AND pr_number=7 ORDER BY head_sha", (REPO,)).fetchall() == [(HEAD, 1), (OLD, 0)]
    assert not any("WITH ranked AS" in s for s in case.sql)


def test_native_engine_reserved_entry_passes_its_initialized_queue(registration, monkeypatch):
    from auto_coder import automation_engine as engine_module
    from auto_coder.automation_config import Candidate
    from auto_coder.automation_engine import AutomationEngine

    case = registration
    engine = AutomationEngine(case.client, AutomationConfig())
    slots = MagicMock()
    monkeypatch.setattr(engine, "_get_implementation_slots", lambda *a: slots)
    monkeypatch.setattr(engine, "_get_local_job_store", MagicMock())
    monkeypatch.setattr(engine, "_is_pr_author_allowed", lambda *a: True)
    labels = MagicMock()
    labels.__enter__.return_value = labels
    monkeypatch.setattr(engine_module, "LabelManager", lambda *a, **k: labels)
    wrong_path = case.path.parent / "other-controller.sqlite3"
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(wrong_path))
    case.sql.clear()
    try:
        result = engine._process_single_candidate_reserved(REPO, Candidate(type="pr", data={"number": 7, "head": {"sha": HEAD, "ref": "feature"}, "labels": []}, priority=0), AutomationConfig())
        assert result.error is None
        assert result.outcome is PRProcessingOutcome.DEFERRED
        assert any("checks are still in progress" in a for a in result.actions)
        assert not wrong_path.exists()
        assert not any("WITH ranked AS" in s or "CREATE TABLE" in s for s in case.sql)
        assert any("INSERT INTO ci_watches" in s for s in case.sql)
    finally:
        engine.invalidations._connection.close()
