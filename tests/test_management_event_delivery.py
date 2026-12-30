"""Exercise the durable handoff with real OAuth state and independently checked TLS posts."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from auto_coder.ci_ready import ReadyEvent, ReadyPage, ReadyUnavailable
from auto_coder.management.action_scopes import READ_SCOPE
from auto_coder.management.event_callback import WebhookTransport
from auto_coder.management.event_delivery import DeliveryQueue, EventDelivery, envelope
from auto_coder.management.event_subscriptions import SubscriptionService
from tests.management_event_receiver import event_receiver
from tests.test_ci_ready_worker import ordinary_ci as ordinary_ci
from tests.test_ci_ready_worker import worker as worker_ci
from tests.test_management_mcp import _issue, real_boundary
from tests.test_management_runtime_mcp import _application, runtime_boundary

TARGET = "beta-worker"
SOURCE = "b" * 32
ARGS = {"target_id": TARGET, "pr_number": 42}


class Stream:
    def __init__(self):
        self.events = []
        self.valid = True
        self.checks = []
        self.truncate = False

    def add(self, pr=42):
        n = len(self.events) + 1
        self.events.append(ReadyEvent(n, f"evt_{n:032x}", "2026-12-20T06:55:40.123456Z", "fixture/beta", pr, f"{n:040x}"))

    def watermark(self):
        return ReadyPage(SOURCE, len(self.events), ())

    def read(self, source, after, limit):
        assert source == SOURCE
        return ReadyPage(source, len(self.events), tuple(self.events[after : after + limit]) if not self.truncate else ())

    def current(self, source, event):
        self.checks.append((source, event))
        return self.valid and source == SOURCE and self.events[event.sequence - 1] == event


@pytest.fixture
def joined(runtime_boundary, real_boundary, event_receiver):
    settings, grants, signed, _, _, _ = runtime_boundary
    app = _application(runtime_boundary)
    stream = Stream()
    stream.add()
    state = real_boundary[-1]
    with TestClient(app, base_url=settings.oauth.canonical_issuer) as client:
        token = _issue(client, settings, signed, "alice", "alice-client")["access_token"]
        grant = grants.authenticate_access(token, settings.oauth.resource, (READ_SCOPE,))
        state["revoke_event_reader"] = lambda: grants.revoke("alice-client", token)

        def restart():
            transport = WebhookTransport(clock=grants.clock)
            service = SubscriptionService(app.state.management_runtime, transport, lambda target: SOURCE + ":" + str(len(stream.events)), lambda t: t == TARGET)
            return EventDelivery(DeliveryQueue(service.store, grants.clock), service, transport, lambda target: stream)

        pump = restart()
        sub = pump.service.subscribe(grant, "pr.ci_ready", ARGS, event_receiver.url, event_receiver.secret)
        assert sub.watermark == SOURCE + ":1"
        yield stream, pump, sub, event_receiver, restart, state, grant
        assert not app.state.management_runtime.journal.list_operations().records


def test_exact_payload_activation_filters_restart_and_two_owners(joined):
    stream, pump, sub, receiver, restart, state, grant = joined
    stream.add(43)
    stream.add()
    second = pump.service.subscribe(grant, "pr.ci_ready", {"target_id": TARGET}, receiver.url, receiver.secret)
    barrier = threading.Barrier(2)

    def run(owner):
        barrier.wait(timeout=10)
        owner.step(sub)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(run, [pump, restart()]))
    restart().step(sub)
    assert len(receiver.events) == 1
    e = stream.events[-1]
    sent = receiver.events[0]
    assert sent.signed_by(receiver.secret)
    assert sent.payload == {"eventId": e.event_id, "name": "pr.ci_ready", "timestamp": e.occurred_at, "cursor": None, "data": {"repository": "fixture/beta", "pr_number": 42, "head_sha": e.head_sha}}
    stream.add()
    receiver.status = 503
    pump.step(sub)
    receiver.status = 200
    pump.step(second)
    assert len(receiver.events) == 3
    assert receiver.events[1].payload == receiver.events[2].payload
    state["now"] += 6
    refreshed = pump.service.subscribe(grant, "pr.ci_ready", ARGS, receiver.url, receiver.secret)
    assert refreshed.activation_id == sub.activation_id
    restart().step(refreshed)
    restart().step(second)
    assert len(receiver.events) == 4
    assert receiver.events[-1].payload == receiver.events[1].payload
    assert receiver.events[-1].headers["webhook-timestamp"] != receiver.events[1].headers["webhook-timestamp"]


@pytest.mark.parametrize("reason", ["unsub", "disabled", "stale", "expired", "outage"])
def test_no_blind_retry_after_restart(joined, reason):
    stream, pump, sub, receiver, restart, state, grant = joined
    stream.add()
    receiver.status = 500
    pump.step(sub)
    assert len(receiver.events) == 1
    if reason == "unsub":
        pump.service.unsubscribe(grant, "pr.ci_ready", ARGS, receiver.url)
    elif reason == "disabled":
        state["disabled"].add("alice")
    elif reason == "stale":
        stream.valid = False
    elif reason == "expired":
        state["now"] = sub.expires_at
    else:
        state["unavailable"] = True
    state["now"] += 6
    restart().step(sub)
    assert len(receiver.events) == 1


@pytest.mark.parametrize("status,count", [(410, 1), (413, 1), (429, 5), (500, 5), (200, 1)])
def test_finite_and_terminal_outcomes(joined, status, count):
    stream, pump, sub, receiver, restart, state, _ = joined
    stream.add()
    receiver.status = status
    for delta in (0, 5, 30, 120, 600, 601):
        state["now"] += delta
        restart().step(sub)
    assert len(receiver.events) == count
    assert len({e.payload["eventId"] for e in receiver.events}) == 1
    assert bool(pump.service.active(TARGET)) == (status != 410)


def test_late_invalidation_after_tls_prevents_post_without_losing_event(joined, monkeypatch):
    stream, pump, sub, receiver, restart, state, _ = joined
    stream.add()
    original = stream.current

    def changing(source, event):
        verdict = original(source, event)
        stream.valid = False
        return verdict

    monkeypatch.setattr(stream, "current", changing)
    pump.step(sub)
    assert len(stream.checks) == 2
    assert not receiver.events
    monkeypatch.setattr(stream, "current", original)
    state["now"] += 16
    stream.valid = True
    restart().step(sub)
    assert len(receiver.events) == 1


def test_truncation_crash_and_stale_claim_cannot_advance(joined):
    stream, pump, sub, receiver, restart, state, _ = joined
    stream.add()
    stream.truncate = True
    with pytest.raises(ReadyUnavailable):
        pump.queue.ingest(sub, stream)
    stream.truncate = False
    pump.queue.ingest(sub, stream)
    first = pump.queue.claim(sub)
    assert first
    assert restart().queue.claim(sub) is None
    state["now"] += 91
    second = restart().queue.claim(sub)
    assert second and first.event == second.event
    pump.queue.settle(sub, first, "acknowledged")
    assert not pump.queue.held(sub, first) and pump.queue.held(sub, second)
    pump.queue.settle(sub, second, "retry")
    state["now"] += 31
    restart().step(sub)
    assert len(receiver.events) == 1


def test_mapping_and_gap_fail_closed(joined):
    stream, pump, sub, receiver, restart, state, _ = joined
    stream.add()
    original = stream.events[-1]
    for wrong in (replace(original, sequence=3), replace(original, repository="foreign/repo")):
        stream.events[-1] = wrong
        pump.step(sub)
    assert not receiver.events
    stream.events[-1] = original
    restart().step(sub)
    assert len(receiver.events) == 1


def test_revocation_during_final_worker_read_blocks_post_and_purges(joined, monkeypatch):
    stream, pump, sub, receiver, _, _, grant = joined
    stream.add()
    original = stream.current

    def removing(source, event):
        result = original(source, event)
        if len(stream.checks) == 2:
            pump.service.unsubscribe(grant, "pr.ci_ready", ARGS, receiver.url)
        return result

    monkeypatch.setattr(stream, "current", removing)
    pump.step(sub)
    assert len(stream.checks) == 2 and not receiver.events
    with pump.service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM ci_event_progress").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM ci_event_pending").fetchone()[0] == 0


def test_stuck_subscriber_keeps_other_delivery_independent(joined, monkeypatch):
    import asyncio

    stream, pump, sub, receiver, _, _, grant = joined
    peer = pump.service.subscribe(grant, "pr.ci_ready", {"target_id": TARGET}, receiver.url, receiver.secret)
    stream.add()
    entered, release, ack = threading.Event(), threading.Event(), threading.Event()
    original = pump.step

    def controlled(item):
        if item == sub:
            entered.set()
            assert release.wait(10)
        elif item == peer:
            original(item)
            ack.set()

    monkeypatch.setattr(pump, "step", controlled)

    async def run():
        pump.start()
        try:
            assert await asyncio.to_thread(entered.wait, 6)
            assert await asyncio.to_thread(ack.wait, 6)
            assert not release.is_set()
        finally:
            release.set()
            await pump.stop()

    asyncio.run(run())
    assert len(receiver.events) == 1
    assert receiver.events[0].headers["x-mcp-subscription-id"] == peer.subscription_id


def test_redacted_acknowledgement_and_unknown_send(joined, caplog):
    stream, pump, sub, receiver, restart, state, _ = joined
    stream.add()
    receiver.respond = lambda request: b""
    with caplog.at_level("INFO", logger="auto_coder.management.event_delivery"):
        pump.step(sub)
        receiver.respond = None
        state["now"] += 6
        restart().step(sub)
    assert len(receiver.events) == 2 and receiver.events[0].payload == receiver.events[1].payload
    messages = [r.getMessage() for r in caplog.records if r.name == "auto_coder.management.event_delivery"]
    assert len(messages) == 2 and "retry" in messages[0] and "acknowledged" in messages[1]
    for hidden in (receiver.url, receiver.secret, "private-token", "fixture/beta", stream.events[-1].head_sha):
        assert all(hidden not in m for m in messages)


@pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")
def test_authenticated_reload_worker_to_verified_webhook(runtime_boundary, event_receiver, tmp_path, monkeypatch, worker_ci):
    import hashlib

    from auto_coder.entity_invalidation import DurableInvalidationQueue
    from auto_coder.management.app import create_management_app
    from tests.ci_ready_support import finish_install, populated_queue, publish_ready
    from tests.test_ci_ready_worker import BRANCH_READS, HEAD, INVENTORY, REPO, _deliver, _process
    from tests.test_management_mcp import _mcp
    from tests.test_management_runtime_mcp import _call
    from tests.test_worker_supervisor_bridge import _live_ready

    settings, grants, signed, policy, _, release = runtime_boundary
    policy.write_text(policy.read_text().replace("fixture/beta", REPO))
    engine, wire, effects = worker_ci
    receiver = event_receiver
    history = tmp_path / "a" / "invalidations.sqlite3"
    populated_queue(history, REPO, monkeypatch)
    monkeypatch.setenv("AUTO_CODER_CI_READY_ENABLED", "1")
    installed = DurableInvalidationQueue(history)
    finish_install(installed)
    initial = installed.readiness.reader(REPO).watermark()
    assert initial.watermark == 0
    registry = {}
    with _live_ready(tmp_path, monkeypatch, "a", registry, target_id=TARGET, repository=REPO) as (_, worker, relay, db, _):

        def reload_app():
            return TestClient(create_management_app(settings, grants, worker_clients={TARGET: worker, "release": release}), base_url=settings.oauth.canonical_issuer)

        monkeypatch.delenv("AUTO_CODER_CI_READY_TARGETS", raising=False)
        with reload_app() as client:
            assert client.app.state.event_subscriptions is None
            token = _issue(client, settings, signed, "alice", "alice-client")["access_token"]
        monkeypatch.setenv("AUTO_CODER_CI_READY_TARGETS", TARGET)
        params = {"name": "pr.ci_ready", "arguments": {"target_id": TARGET, "pr_number": 7}, "delivery": {"mode": "webhook", "url": receiver.url, "secret": receiver.secret}}
        with reload_app() as client:
            assert _call(client, token, "auto_coder_targets", {})["targets"][0]["target_id"] == TARGET
            assert _mcp(client, token, "events/list", 2).json()["result"]["events"][0]["name"] == "pr.ci_ready"
            assert _mcp(client, token, "events/subscribe", 3, params).json()["result"]["id"]
            assert len(receiver.verifications) == 1
        publish_ready(db, REPO, 43, "3" * 40)
        engine.invalidations = DurableInvalidationQueue(db)
        source = relay.watermark()
        native = engine.invalidations.readiness.reader(REPO).watermark()
        assert native == ReadyPage(initial.source_id, 2, ())
        scoped_id = hashlib.sha256(f"{registry[TARGET].binding_digest}\n{native.source_id}".encode()).hexdigest()[:32]
        assert source == ReadyPage(scoped_id, 2, ())
        assert source.source_id != native.source_id
        assert _deliver(engine).status_code == 200
        assert _deliver(engine).status_code == 200
        assert wire.sent == []
        _process(engine)
        (e,) = relay.read(source.source_id, source.watermark, 2).events
        assert e.head_sha == HEAD and e.pr_number == 7
        assert [r for r in wire.sent if r[0] != "pulls/7"] == INVENTORY * 2 + BRANCH_READS
        baseline = wire.sent.copy()
        assert effects == ["ordinary review"]
        sent = threading.Event()

        def signal(req):
            result = b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"
            sent.set()
            return result

        receiver.respond = signal
        with reload_app() as client:
            assert sent.wait(12)
        assert len(receiver.events) == 1
        assert receiver.events[0].signed_by(receiver.secret)
        assert receiver.events[0].payload == envelope(e)
        with reload_app() as client:
            params["delivery"].pop("secret")
            assert _mcp(client, token, "events/unsubscribe", 4, params).json()["result"] == {}
            assert not client.app.state.management_runtime.journal.list_operations().records
        assert len(receiver.events) == 1
        assert wire.sent == baseline and effects == ["ordinary review"]


def test_identity_disabled_while_final_worker_read_is_in_flight(joined, monkeypatch):
    stream, pump, sub, receiver, _, state, _ = joined
    stream.add()
    original = stream.current

    def disabling(source, event):
        result = original(source, event)
        if len(stream.checks) == 2:
            state["disabled"].add("alice")
        return result

    monkeypatch.setattr(stream, "current", disabling)
    pump.step(sub)
    assert len(stream.checks) == 2 and not receiver.events


def test_revoked_grant_skips_private_read(joined, monkeypatch):
    stream, pump, sub, receiver, _, state, _ = joined
    stream.add()
    state["revoke_event_reader"]()
    monkeypatch.setattr(pump, "relay", lambda target: pytest.fail("private read for revoked grant"))
    pump.step(sub)
    assert not receiver.events


def test_specification_grant_is_exact_and_cannot_override_product_filter(joined, monkeypatch):
    import json

    from auto_coder.ci_ready import SpecificationEvent

    stream, pump, filtered, receiver, restart, state, grant = joined
    wide = pump.service.subscribe(grant, "pr.ci_ready", {"target_id": TARGET}, receiver.url, receiver.secret)
    spec = "fixture/beta-spec"

    def allow(item):
        return [item.subscription_id, item.activation_id, item.target_id, item.repository, spec]

    def occurrence():
        stream.add()
        event = SpecificationEvent(**vars(stream.events[-1]), kind="spec_pr.updated", specification_repository=spec, issues=(17,))
        stream.events[-1] = event
        return event

    denied = [[], [allow(filtered)], [allow(wide), allow(wide)]]
    for index in range(len(allow(wide))):
        mismatched = allow(wide)
        mismatched[index] = "wrong"
        denied.append([mismatched])
    for incorrect in denied:
        monkeypatch.setenv("AUTO_CODER_SPEC_PR_EVENTS", json.dumps(incorrect))
        occurrence()
        pump.step(wide)
        pump.step(filtered)
    assert not receiver.events and not stream.checks

    monkeypatch.setenv("AUTO_CODER_SPEC_PR_EVENTS", json.dumps([allow(wide)]))
    event = occurrence()
    receiver.status = 503
    pump.step(wide)
    assert len(receiver.events) == 1 and receiver.events[0].payload == envelope(event)
    state["now"] += 6
    monkeypatch.delenv("AUTO_CODER_SPEC_PR_EVENTS")
    restart().step(wide)
    assert len(receiver.events) == 1
    monkeypatch.setenv("AUTO_CODER_SPEC_PR_EVENTS", json.dumps([allow(wide)]))
    receiver.status = 204
    state["now"] += 16
    restart().step(wide)
    assert [post.payload for post in receiver.events] == [envelope(event)] * 2
    stream.add()
    restart().step(filtered)
    assert receiver.events[-1].payload == envelope(stream.events[-1])
    assert len(receiver.events) == 3
