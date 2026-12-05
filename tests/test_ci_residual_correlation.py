"""Durable 300-second residuals are independent of immediate known-PR wakes."""

import asyncio
import hashlib
import hmac
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import CIWebhookDelivery, DurableInvalidationQueue
from auto_coder.util.gh_cache import create_controller_client
from auto_coder.webhook_server import create_app
from tests.test_ci_cancellation_recovery import recovery as recovery
from tests.test_ci_commit_correlation_credentials import REPO, ReadProvider
from tests.test_ci_commit_correlation_credentials import wire as wire

HEAD = "a" * 40
OTHER = "b" * 40


def drain(queue, client):
    asyncio.run(AutomationEngine._drain_ci_webhooks(SimpleNamespace(invalidations=queue, github=client), REPO))


def consume(queue):
    numbers = []
    while claim := queue.claim(REPO):
        numbers.append(claim.identity.number)
        assert queue.begin_processing(claim)
        assert queue.complete(claim) is False
    return numbers


def pending(queue):
    return queue._connection.execute("SELECT delivery_id FROM ci_webhook_deliveries WHERE correlation_pending = 1 ORDER BY delivery_id").fetchall()


def accept(queue, name, now, *, head=HEAD, numbers=()):
    return queue.accept_ci_delivery(CIWebhookDelivery(REPO, name, "workflow_job", "completed", numbers, head, run_id="998", run_attempt=2, job_id="1001", conclusion="cancelled"), now=now)


def test_signed_terminal_job_wakes_known_pr_before_residual_then_finds_secondary_after_restart(tmp_path, wire, monkeypatch):
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    client = create_controller_client(REPO, auth_provider=ReadProvider())
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    # A recent complete observation establishes the successful-read interval.
    assert accept(queue, "seed", wire.now[0] - 3)
    wire.replies.append((200, [], {}))
    drain(queue, client)
    base = wire.now[0]
    queue.ensure_ci_watch(REPO, 3035, HEAD, now=base + 300)
    # Numbered completion was already serviced; only a later job event remains.
    assert accept(queue, "numbered", base, numbers=(3035,))
    wire.now[0] = base + 2
    drain(queue, client)
    assert consume(queue) == [3035]
    wire.now[0] = base + 5
    engine = SimpleNamespace(invalidations=queue, github=client, _invalidation_wake_event=None)
    monkeypatch.setattr("auto_coder.webhook_server.init_dashboard", lambda *_args, **_kwargs: None)
    raw = json.dumps({"repository": {"full_name": REPO}, "action": "completed", "workflow_job": {"id": 1001, "run_id": 998, "run_attempt": 2, "head_sha": HEAD, "conclusion": "cancelled"}}).encode()
    secret = "synthetic"
    headers = {"Content-Type": "application/json", "X-GitHub-Event": "workflow_job", "X-GitHub-Delivery": "terminal", "X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()}
    with TestClient(create_app(engine, REPO, github_secret=secret)) as http:
        assert http.post("/hooks/github", content=raw, headers=headers).status_code == 200
        assert http.post("/hooks/github", content=raw, headers=headers).status_code == 200
    assert pending(queue) == [("terminal",)]
    wire.now[0] = base + 7
    drain(queue, client)
    assert consume(queue) == [3035]
    assert len(wire.sent) == 1
    epoch = queue._connection.execute("SELECT observation_epoch FROM ci_watches").fetchone()[0]
    reopened = DurableInvalidationQueue(path)
    reopened.recover(REPO)
    wire.now[0] = base + 299.9
    drain(reopened, client)
    assert len(wire.sent) == 1
    assert consume(reopened) == []
    wire.now[0] = base + 300
    url = f"https://api.github.com/repos/{REPO}/commits/{HEAD}/pulls?page=2"
    wire.replies.extend([(200, [{"number": 3035}], {"Link": f'<{url}>; rel="next"'}), (200, [{"number": 3036}], {})])
    drain(reopened, client)
    assert consume(reopened) == [3036]
    assert pending(reopened) == []
    assert reopened._connection.execute("SELECT pr_number, applied FROM ci_delivery_targets WHERE delivery_id = 'terminal' ORDER BY pr_number").fetchall() == [(3035, 1), (3036, 1)]
    assert reopened._connection.execute("SELECT observation_epoch FROM ci_watches").fetchone()[0] == epoch
    assert reopened.ci_recovery_signal_state(REPO, HEAD)[1] is True
    assert all(request.headers.get("Authorization", "").startswith("Bearer installation-") for request in wire.sent)
    wire.now[0] = base + 600
    drain(reopened, client)
    assert len(wire.sent) == 3  # clean scopes do not poll


def test_repeated_bursts_make_fewer_real_production_client_requests(tmp_path, wire, monkeypatch):
    queue = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    client = create_controller_client(REPO, auth_provider=ReadProvider())
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    base = wire.now[0]
    wire.replies.extend([(200, [{"number": 42}], {})] * 10)
    for index in range(10):
        wire.now[0] = base + index * 30
        assert accept(queue, f"job-{index}", wire.now[0])
        wire.now[0] += 2
        drain(queue, client)
        consume(queue)
    assert len(wire.sent) == 1
    assert len(pending(queue)) == 9
    reopened = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    reopened.recover(REPO)
    wire.now[0] = base + 302
    wire.replies[:] = [(200, [{"number": 42}, {"number": 43}], {})]
    drain(reopened, client)
    assert sorted(consume(reopened)) == [42, 43]
    assert len(wire.sent) == 2
    assert pending(reopened) == []
    assert reopened._connection.execute("SELECT count(*) FROM ci_delivery_targets WHERE pr_number = 43").fetchone() == (9,)
    print("ten_separate_bursts spacing=30s current=10 candidate=2")


@pytest.mark.parametrize("prior", [[], [{"number": 3027}]])
def test_empty_or_merged_only_success_never_settles_future_delivery(tmp_path, wire, monkeypatch, prior):
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    client = create_controller_client(REPO, auth_provider=ReadProvider())
    base = wire.now[0]
    assert accept(queue, "before", base - 3)
    wire.replies.append((200, prior, {}))
    drain(queue, client)
    consume(queue)
    wire.now[0] = base + 3
    assert accept(queue, "after", wire.now[0])
    assert accept(queue, "direct-new-pr", wire.now[0], numbers=(3036,))
    wire.now[0] += 2
    drain(queue, client)
    assert consume(queue) == [3036]
    assert len(wire.sent) == 1
    queue = DurableInvalidationQueue(path)
    queue.recover(REPO)
    assert pending(queue) == [("after",)]
    wire.now[0] = base + 300
    wire.replies.append((200, [{"number": 3036}], {}))
    drain(queue, client)
    assert consume(queue) == [3036]
    assert pending(queue) == []
    assert queue._connection.execute("SELECT count(*) FROM ci_delivery_targets WHERE delivery_id = 'before'").fetchone() == (len(prior),)


def test_supersession_and_retry_deadline_survive_new_delivery_and_restart(tmp_path, wire, monkeypatch):
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    assert accept(queue, "first", wire.now[0] - 3)
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert accept(queue, "during", wire.now[0])
    assert queue.finish_ci_correlation(REPO, HEAD, [42]) is False
    assert queue._connection.execute("SELECT count(*) FROM ci_delivery_targets").fetchone() == (0,)
    assert len(pending(queue)) == 2
    assert queue._connection.execute("SELECT count(*) FROM ci_correlation_schedule").fetchone() == (0,)
    wire.now[0] += 2
    assert queue.claim_ci_correlation(REPO) == HEAD
    queue.release_ci_correlation(REPO, HEAD, retry_after=600)
    retry_at = wire.now[0] + 600
    wire.now[0] += 5
    assert accept(queue, "after-failure", wire.now[0])
    queue = DurableInvalidationQueue(path)
    queue.recover(REPO)
    wire.now[0] = retry_at - 0.1
    assert queue.claim_ci_correlation(REPO) is None
    wire.now[0] = retry_at
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, [42]) is True
    assert pending(queue) == []
    assert queue._connection.execute("SELECT count(*) FROM ci_delivery_targets").fetchone() == (3,)


def test_partial_quota_response_retains_secondary_obligation_and_local_progress(tmp_path, wire, monkeypatch):
    queue = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    queue.ensure_ci_watch(REPO, 42, HEAD, now=wire.now[0] + 300)
    assert accept(queue, "job", wire.now[0] - 3)
    client = create_controller_client(REPO, auth_provider=ReadProvider())
    url = f"https://api.github.com/repos/{REPO}/commits/{HEAD}/pulls?page=2"
    wire.replies.append((200, [{"number": 42}], {"Link": f'<{url}>; rel="next"', "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(wire.now[0] + 600))}))
    drain(queue, client)
    assert consume(queue) == [42]
    assert pending(queue) == [("job",)]
    assert len(wire.sent) == 1
    wire.now[0] += 600
    wire.replies.extend([(200, [{"number": 42}], {"Link": f'<{url}>; rel="next"'}), (200, [{"number": 43}], {})])
    drain(queue, client)
    assert pending(queue) == []
    # 42's periodic watch may also be due; there is still exactly one new B.
    assert 43 in consume(queue)
    assert queue._connection.execute("SELECT count(*) FROM ci_delivery_targets").fetchone() == (2,)


@pytest.mark.parametrize("kind", ["retired", "other-head", "foreign"])
def test_unsafe_local_hints_do_not_wake_before_residual(tmp_path, wire, monkeypatch, kind):
    queue = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    queue.ensure_ci_watch("foreign/repo" if kind == "foreign" else REPO, 42, OTHER if kind == "other-head" else HEAD, now=wire.now[0] + 300)
    if kind == "retired":
        queue.retire_ci_watches(REPO, 42)
    assert accept(queue, "job", wire.now[0] - 3)
    assert queue._connection.execute("SELECT count(*) FROM ci_delivery_targets").fetchone() == (0,)
    assert pending(queue) == [("job",)]


def test_completion_rollback_keeps_markers_and_targets_atomic(tmp_path, wire, monkeypatch):
    queue = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    queue.ensure_ci_watch(REPO, 42, HEAD, now=wire.now[0] + 300)
    assert accept(queue, "job", wire.now[0] - 3)
    assert queue.claim_ci_correlation(REPO) == HEAD
    queue._connection.execute("CREATE TRIGGER reject_b BEFORE INSERT ON ci_delivery_targets WHEN NEW.pr_number = 43 BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic"):
        queue.finish_ci_correlation(REPO, HEAD, [42, 43])
    assert pending(queue) == [("job",)]
    assert queue._connection.execute("SELECT pr_number FROM ci_delivery_targets").fetchall() == []
    assert queue._connection.execute("SELECT pr_number FROM ci_provisional_wakes").fetchall() == [(42,)]
    assert queue._connection.execute("SELECT count(*) FROM ci_correlation_schedule").fetchone() == (0,)
    queue._connection.execute("DROP TRIGGER reject_b")
    assert queue.finish_ci_correlation(REPO, HEAD, [42, 43]) is True
    assert pending(queue) == []


def test_multi_watch_union_retains_residual_and_only_new_target_advances(tmp_path, wire, monkeypatch):
    queue = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    for number, workflow in [(42, ""), (42, "ci.yml"), (43, "")]:
        queue.ensure_ci_watch(REPO, number, HEAD, workflow, now=wire.now[0] + 300)
    assert accept(queue, "multi", wire.now[0] - 3)
    assert not accept(queue, "multi", wire.now[0])
    assert pending(queue) == [("multi",)]
    assert queue._connection.execute("SELECT pr_number FROM ci_delivery_targets ORDER BY pr_number").fetchall() == []
    assert queue._connection.execute("SELECT pr_number FROM ci_provisional_wakes ORDER BY pr_number").fetchall() == [(42,), (43,)]
    assert queue.promote_due_ci(REPO) == 2
    assert consume(queue) == [42, 43]
    epochs = queue._connection.execute("SELECT observation_epoch FROM ci_watches ORDER BY pr_number, workflow_id").fetchall()
    assert epochs == [(1,), (1,), (1,)]
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, [42, 43, 44]) is True
    assert queue._connection.execute("SELECT observation_epoch FROM ci_watches ORDER BY pr_number, workflow_id").fetchall() == epochs
    assert queue.promote_due_ci(REPO) == 1
    assert consume(queue) == [44]
    assert not accept(queue, "multi", wire.now[0] + 70)
    assert pending(queue) == []


def test_rate_deadline_does_not_slide_but_known_batch_keeps_ten_second_cap(tmp_path, wire, monkeypatch):
    queue = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    base = wire.now[0]
    assert accept(queue, "seed", base - 3)
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, []) is True
    queue.ensure_ci_watch(REPO, 42, HEAD, now=base + 300)
    for index in range(24):
        assert accept(queue, f"job-{index}", base + 1 + index * 0.5)
    assert queue._connection.execute("SELECT eligible_at FROM ci_pending_prs").fetchone() == (base + 11,)
    assert queue._connection.execute("SELECT eligible_at FROM ci_correlations").fetchone() == (base + 300,)
    wire.now[0] = base + 11
    assert queue.promote_due_ci(REPO) == 1
    assert consume(queue) == [42]
    assert len(pending(queue)) == 24
    wire.now[0] = base + 300
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, [42, 43]) is True
    assert queue.promote_due_ci(REPO) == 1
    assert consume(queue) == [43]
    assert queue._connection.execute("SELECT observation_epoch FROM ci_watches").fetchone() == (24,)
    assert queue._connection.execute("SELECT count(*) FROM ci_delivery_targets WHERE pr_number = 43").fetchone() == (24,)


def test_migrate_old_schema_only_marks_extant_unresolved_generation(tmp_path, wire, monkeypatch):
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    assert accept(queue, "settled-empty", wire.now[0] - 3)
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, []) is True
    wire.now[0] += 310
    assert accept(queue, "unresolved", wire.now[0] - 3)
    assert accept(queue, "numbered", wire.now[0] - 3, numbers=(42,))
    with queue._connection:
        queue._connection.execute("ALTER TABLE ci_webhook_deliveries DROP COLUMN correlation_pending")
        queue._connection.execute("DROP TABLE ci_correlation_schedule")
    queue._connection.close()
    queue = DurableInvalidationQueue(path)
    queue.recover(REPO)
    assert pending(queue) == [("unresolved",)]
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, [43]) is True
    assert queue._connection.execute("SELECT delivery_id FROM ci_delivery_targets WHERE pr_number = 43").fetchall() == [("unresolved",)]


def test_production_drain_discards_inflight_response_and_retains_both_deliveries(tmp_path, wire, monkeypatch):
    import httpx

    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    receiver = DurableInvalidationQueue(path)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    assert accept(queue, "first", wire.now[0] - 3)
    original = httpx.HTTPTransport.handle_request

    def send(transport, request):
        if not wire.sent:
            assert accept(receiver, "during-page", wire.now[0])
        return original(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    client = create_controller_client(REPO, auth_provider=ReadProvider())
    wire.replies.append((200, [{"number": 99}], {}))
    drain(queue, client)
    assert consume(queue) == []
    assert len(pending(queue)) == 2
    assert queue._connection.execute("SELECT count(*) FROM ci_correlation_schedule").fetchone() == (0,)
    reopened = DurableInvalidationQueue(path)
    reopened.recover(REPO)
    wire.now[0] += 2
    wire.replies.append((200, [{"number": 42}, {"number": 43}], {}))
    drain(reopened, client)
    assert consume(reopened) == [42, 43]
    assert pending(reopened) == []
    assert reopened._connection.execute("SELECT count(*) FROM ci_delivery_targets").fetchone() == (4,)


def test_settlement_reserves_writer_before_reading_generation(tmp_path, wire, monkeypatch):
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    receiver = DurableInvalidationQueue(path)
    receiver._connection.execute("PRAGMA busy_timeout = 0")
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    assert accept(queue, "first", wire.now[0] - 3)
    assert queue.claim_ci_correlation(REPO) == HEAD
    blocked = []

    def interleave(statement):
        if statement.startswith("SELECT observation_epoch, first_seen"):
            try:
                receiver._connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                blocked.append(str(error))
            else:
                receiver._connection.rollback()

    queue._connection.set_trace_callback(interleave)
    try:
        assert queue.finish_ci_correlation(REPO, HEAD, [42]) is True
    finally:
        queue._connection.set_trace_callback(None)
    assert blocked == ["database is locked"]
    assert accept(receiver, "after-settlement", wire.now[0])
    assert pending(receiver) == [("after-settlement",)]
    assert receiver._connection.execute("SELECT eligible_at FROM ci_correlations").fetchone() == (wire.now[0] + 300,)


def test_existing_columns_backfill_legacy_pending_without_reviving_settled_empty(tmp_path, wire, monkeypatch):
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    base = wire.now[0]
    assert accept(queue, "old-empty", base - 3)
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, []) is True
    # Normal old completion deletes its scope but does not understand the flag.
    with queue._connection:
        queue._connection.execute("UPDATE ci_webhook_deliveries SET correlation_pending = 1 WHERE delivery_id = 'old-empty'")
    reopened = DurableInvalidationQueue(path)
    reopened.recover(REPO)
    assert pending(reopened) == []
    assert reopened.claim_ci_correlation(REPO) is None
    wire.now[0] = base + 310
    assert accept(reopened, "old-pending", wire.now[0])
    # #3037 defaults the existing column to zero; the live scope is its proof
    # of an unresolved generation. The earlier settled-empty receipt is older.
    with reopened._connection:
        reopened._connection.execute("UPDATE ci_webhook_deliveries SET correlation_pending = 0 WHERE delivery_id = 'old-pending'")
        reopened._connection.execute("UPDATE ci_correlations SET eligible_at = ?", (base + 910,))
    reopened = DurableInvalidationQueue(path)
    reopened.recover(REPO)
    assert pending(reopened) == [("old-pending",)]
    assert accept(reopened, "new-receipt", base + 315)
    assert reopened._connection.execute("SELECT eligible_at FROM ci_correlations").fetchone() == (base + 910,)
    wire.now[0] = base + 909.9
    assert reopened.claim_ci_correlation(REPO) is None
    wire.now[0] = base + 910
    assert reopened.claim_ci_correlation(REPO) == HEAD
    assert reopened.finish_ci_correlation(REPO, HEAD, [42]) is True
    assert reopened._connection.execute("SELECT delivery_id FROM ci_delivery_targets ORDER BY delivery_id").fetchall() == [("new-receipt",), ("old-pending",)]
    assert pending(reopened) == []


def test_provisional_materialization_before_wake_does_not_duplicate_epoch_or_evidence(tmp_path, wire, monkeypatch):
    queue = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    queue.ensure_ci_watch(REPO, 42, HEAD, now=wire.now[0] + 300)
    assert accept(queue, "known", wire.now[0] - 3)
    assert queue._connection.execute("SELECT count(*) FROM ci_delivery_targets").fetchone() == (0,)
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, [42, 43]) is True
    assert queue._connection.execute("SELECT observation_epoch FROM ci_watches").fetchone() == (1,)
    assert queue.promote_due_ci(REPO) == 2
    assert sorted(consume(queue)) == [42, 43]
    assert queue._connection.execute("SELECT count(*) FROM github_deliveries").fetchone() == (2,)
    assert queue._connection.execute("SELECT pr_number, applied FROM ci_delivery_targets ORDER BY pr_number").fetchall() == [(42, 1), (43, 1)]
    assert queue._connection.execute("SELECT applied FROM ci_provisional_wakes").fetchone() == (1,)
    assert queue.promote_due_ci(REPO) == 0


def test_equal_receipt_times_do_not_revive_prior_settled_empty_generation(tmp_path, wire, monkeypatch):
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    assert accept(queue, "empty", wire.now[0] - 3)
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, []) is True
    assert accept(queue, "later-generation", wire.now[0] - 3)
    with queue._connection:
        queue._connection.execute("UPDATE ci_webhook_deliveries SET correlation_pending = CASE WHEN delivery_id = 'empty' THEN 1 ELSE 0 END")
    queue = DurableInvalidationQueue(path)
    queue.recover(REPO)
    assert pending(queue) == [("later-generation",)]
    wire.now[0] += 300
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, [43]) is True
    assert queue._connection.execute("SELECT delivery_id FROM ci_delivery_targets").fetchall() == [("later-generation",)]


def test_legacy_consumed_unacknowledged_provisional_wake_is_requeued_once(tmp_path, wire, monkeypatch):
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    queue.ensure_ci_watch(REPO, 42, HEAD, now=wire.now[0] + 300)
    assert accept(queue, "known", wire.now[0] - 3)
    # The verified #3037 path consumes this batch without seeing the separate
    # provisional table. This fixture represents that supported handoff state.
    with queue._connection:
        queue._connection.execute("DELETE FROM ci_pending_prs")
    queue = DurableInvalidationQueue(path)
    queue.recover(REPO)
    assert queue.promote_due_ci(REPO) == 1
    assert consume(queue) == [42]
    assert queue._connection.execute("SELECT applied FROM ci_provisional_wakes").fetchone() == (1,)
    queue = DurableInvalidationQueue(path)
    queue.recover(REPO)
    assert queue.promote_due_ci(REPO) == 0
    assert consume(queue) == []
    assert queue.claim_ci_correlation(REPO) == HEAD
    assert queue.finish_ci_correlation(REPO, HEAD, [42, 43]) is True
    assert queue.promote_due_ci(REPO) == 1
    assert consume(queue) == [43]
    assert queue._connection.execute("SELECT count(*) FROM github_deliveries WHERE entity_number = 42").fetchone() == (1,)


def test_compatibility_fresh_observations_do_not_replay_native_rerun(recovery):
    api, run, _, _ = recovery
    api.jobs[1]["conclusion"] = "success"
    assert run().status == "accepted"
    reads_after_acceptance = len(api.calls)
    for _ in range(2):
        result = run()  # each call reopens the real durable recovery store
        assert result.status == "deferred"
        assert result.reason == "logical_job_already_claimed"
    assert len(api.calls) > reads_after_acceptance
    assert len(api.posts) == 1
