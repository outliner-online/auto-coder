"""Production OAuth, real HTTPS challenges and independent SQLite connections."""

import base64
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event

import pytest
from starlette.testclient import TestClient

from auto_coder.management.action_scopes import READ_SCOPE
from auto_coder.management.event_callback import CallbackEndpointError, WebhookTransport
from auto_coder.management.event_subscriptions import EVENT_NAME, SubscriptionService
from auto_coder.management.oauth_grants import Denied, InvalidGrant, InvalidRequest, Unavailable
from tests.management_event_receiver import event_receiver
from tests.test_management_mcp import _issue, real_boundary
from tests.test_management_runtime_mcp import _application, runtime_boundary

TARGET = "beta-worker"
ARGS = {"target_id": TARGET, "pr_number": 42}


def _secret():
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


class Scenario:
    def __init__(self, boundary, receiver):
        self.settings, self.grants, signed, self.policy, self.beta, _release = boundary
        self.receiver = receiver
        app = _application(boundary)
        self.runtime = app.state.management_runtime
        self.reads = []
        with TestClient(app, base_url=self.settings.oauth.canonical_issuer) as client:
            self.token = _issue(client, self.settings, signed, "alice", "alice-client")
            self.alice = self.reader(self.token)
            self.bob = self.reader(_issue(client, self.settings, signed, "bob", "bob-client"))
            # The shared helper selects a registered redirect from its uid
            # argument. Authenticate Alice through the second client as well.
            self.other_client = self.reader(_issue(client, self.settings, lambda _: signed("alice"), "bob", "bob-client"))
            assert self.other_client.principal == self.alice.principal and self.other_client.client_id != self.alice.client_id
        self.service = self.reopen()

    def reader(self, token):
        return self.grants.authenticate_access(token["access_token"], self.settings.oauth.resource, (READ_SCOPE,))

    def watermark(self, target):
        self.reads.append(target)
        return "f" * 32 + ":" + str(len(self.reads))

    def reopen(self):
        return SubscriptionService(self.runtime, WebhookTransport(), self.watermark, lambda target: target == TARGET)

    def subscribe(self, *, service=None, reader=None, arguments=ARGS, secret=None, ttl=None, url=None):
        return (service or self.service).subscribe(reader or self.alice, EVENT_NAME, arguments, url or self.receiver.url, secret or self.receiver.secret, ttl)

    def remove(self, reader, *, service=None):
        (service or self.service).unsubscribe(reader, EVENT_NAME, ARGS, self.receiver.url)


@pytest.fixture
def scenario(runtime_boundary, event_receiver):
    return Scenario(runtime_boundary, event_receiver)


def _echo(request):
    body = json.dumps({"challenge": request.payload["challenge"]}).encode()
    return b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body


def test_canonical_creation_during_two_real_challenges_and_isolated_removal(scenario):
    s = scenario
    barrier = Barrier(2)

    def together(request):
        barrier.wait(timeout=5)
        return _echo(request)

    s.receiver.respond = together
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(s.subscribe)
        two = pool.submit(s.subscribe, service=s.reopen(), arguments={"pr_number": 42, "target_id": TARGET})
        first = one.result(timeout=15)
        assert first == two.result(timeout=15)
    s.receiver.respond = None
    assert len(s.receiver.verifications) == 2
    assert all(item.headers["x-mcp-subscription-id"] == first.subscription_id for item in s.receiver.verifications)
    assert first.repository == "fixture/beta" and first.pr_number == 42
    assert s.reopen().active(TARGET) == (first,)
    others = (
        s.subscribe(reader=s.bob),
        s.subscribe(reader=s.other_client),
        s.subscribe(arguments={"target_id": TARGET}),
        s.subscribe(url=s.receiver.url + "&other=1"),
    )
    assert len({item.subscription_id for item in (first, *others)}) == 5
    current = s.service.active(TARGET, limit=1)[0]
    assert (current, *s.service.active(TARGET, after=current.subscription_id)) == s.service.active(TARGET)
    s.remove(s.alice)
    s.remove(s.alice, service=s.reopen())
    assert s.reopen().authorize(first.subscription_id, first.revision) is None
    assert set(s.reopen().active(TARGET)) == set(others)
    recreated = s.subscribe()
    assert recreated.subscription_id == first.subscription_id and recreated.activation_id != first.activation_id and recreated.watermark != first.watermark
    assert not s.service.remove_if_current(first.subscription_id, first.revision)
    assert not s.receiver.events


@pytest.mark.parametrize("winner_ttl_ms", [5000, 7000])
def test_concurrent_creation_checks_granted_lifetime_at_the_transaction_boundary(scenario, real_boundary, monkeypatch, winner_ttl_ms):
    s = scenario
    state = real_boundary[-1]
    start = state["now"]
    other = s.reopen()
    activate = s.service.store.activate
    winners = []

    def commit_later_request_first(record, **options):
        # The first caller has already calculated its expiration. Another
        # connection verifies the same callback and commits before the first.
        state["now"] += 0.25
        winners.append(s.subscribe(service=other, ttl=winner_ttl_ms))
        return activate(record, **options)

    monkeypatch.setattr(s.service.store, "activate", commit_later_request_first)
    if winner_ttl_ms == 5000:
        assert s.subscribe(ttl=5000) == winners[0]
    else:
        with pytest.raises(Unavailable):
            s.subscribe(ttl=5000)
    assert len(s.receiver.verifications) == 2
    assert winners[0].expires_at == start + 0.25 + winner_ttl_ms / 1000
    assert s.reopen().active(TARGET) == (winners[0],)


@pytest.mark.parametrize("existing", [False, True])
def test_remove_while_challenge_is_in_flight_cannot_be_undone_by_delayed_activation(scenario, existing):
    s = scenario
    other = s.subscribe(reader=s.bob)
    if existing:
        s.subscribe()
    pending, resume = Event(), Event()

    def pause(request):
        pending.set()
        assert resume.wait(timeout=5)
        return _echo(request)

    s.receiver.respond = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(s.subscribe, service=s.reopen())
        try:
            assert pending.wait(timeout=5)
            s.remove(s.alice)
        finally:
            resume.set()
        with pytest.raises(Unavailable):
            stale.result(timeout=12)
    s.remove(s.alice, service=s.reopen())
    assert s.reopen().active(TARGET) == (other,)
    assert not s.receiver.events


def test_failed_or_stale_key_rotation_cannot_replace_a_newer_verified_refresh(scenario):
    s = scenario
    first = s.subscribe()
    old, new = _secret(), _secret()
    s.receiver.keys = (s.receiver.secret, old, new)
    s.receiver.status = 503
    with pytest.raises(CallbackEndpointError):
        s.subscribe(secret=new)
    assert s.service.active(TARGET) == (first,)
    s.receiver.status = 200
    pending, resume = Event(), Event()

    def pause(request):
        if request.signed_by(old):
            pending.set()
            assert resume.wait(timeout=5)
        return _echo(request)

    s.receiver.respond = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(s.subscribe, service=s.reopen(), secret=old)
        try:
            assert pending.wait(timeout=5)
            latest = s.subscribe(secret=new)
        finally:
            resume.set()
        with pytest.raises(Unavailable):
            stale.result(timeout=12)
    active = s.reopen().authorize(latest.subscription_id, latest.revision)
    assert active.secret == new and active.previous_secret == s.receiver.secret
    assert s.service.authorize(first.subscription_id, first.revision) is None
    assert latest.watermark == first.watermark and latest.activation_id == first.activation_id


def test_expiry_rotation_and_oauth_refresh_are_independent_of_access_lifetime(scenario, real_boundary):
    s = scenario
    state = real_boundary[-1]
    first = s.subscribe(ttl=None)
    assert first.expires_at == state["now"] + 3600
    state["now"] += 31
    assert s.service.authorize(first.subscription_id, first.revision) is not None
    rotated = s.grants.refresh("alice-client", s.token["refresh_token"], s.settings.oauth.resource)
    grant = s.reader({"access_token": rotated.access_token})
    new = _secret()
    s.receiver.keys = (new,)
    refreshed = s.subscribe(reader=grant, secret=new, ttl=400_000)
    assert (refreshed.subscription_id, refreshed.activation_id, refreshed.watermark) == (first.subscription_id, first.activation_id, first.watermark)
    assert refreshed.expires_at == state["now"] + 400 and refreshed.revision > first.revision
    assert s.reads == [TARGET]
    current = s.reopen().authorize(refreshed.subscription_id, refreshed.revision)
    assert current.previous_secret == s.receiver.secret and current.previous_until == state["now"] + 300
    assert s.receiver.url not in repr(current) and new not in repr(current) and s.receiver.secret not in repr(current)
    database = s.service.store.path
    assert database.stat().st_mode & 0o777 == 0o600 and database.parent.stat().st_mode & 0o777 == 0o700
    assert all(s.token[key].encode() not in database.read_bytes() for key in ("access_token", "refresh_token"))
    state["now"] += 300
    assert s.reopen().authorize(refreshed.subscription_id, refreshed.revision).previous_secret is None
    state["now"] = refreshed.expires_at
    assert not s.service.active(TARGET) and s.service.authorize(refreshed.subscription_id, refreshed.revision) is None


@pytest.mark.parametrize("failure", ["revoke", "disabled", "policy", "mapping", "identity_outage", "store_loss"])
def test_current_authority_required_on_each_attempt(scenario, real_boundary, failure):
    s = scenario
    state = real_boundary[-1]
    item = s.subscribe()
    if failure == "revoke":
        s.grants.revoke("alice-client", s.token["refresh_token"])
    elif failure == "disabled":
        state["disabled"].add("alice")
    elif failure == "policy":
        real_boundary[-2].write_text(json.dumps({"project_id": s.settings.oauth.firebase_project_id, "allowed_uids": ["bob"]}))
    elif failure == "mapping":
        s.beta.config = replace(s.beta.config, repository="other/repo")
        s.policy.write_text("profile: beta\ntargets:\n  beta-worker:\n    channel: beta\n    repositories: [other/repo]\n")
        with pytest.raises(Denied):
            s.subscribe()
    elif failure == "identity_outage":
        state["unavailable"] = True
    else:
        s.service.store.path.rename(s.service.store.path.with_suffix(".held"))
    if failure in ("identity_outage", "store_loss"):
        with pytest.raises(Unavailable):
            s.service.authorize(item.subscription_id, item.revision)
    else:
        assert s.service.authorize(item.subscription_id, item.revision) is None
    assert len(s.receiver.requests) == 1 and not s.receiver.events


def test_removal_during_account_recheck_withholds_previously_loaded_keys(scenario, monkeypatch):
    s = scenario
    item = s.subscribe()
    other = s.reopen()
    account = s.grants.identity.recheck_identity

    def disconnect(principal):
        assert other.remove_if_current(item.subscription_id, item.revision)
        return account(principal)

    monkeypatch.setattr(s.grants.identity, "recheck_identity", disconnect)
    assert s.service.authorize(item.subscription_id, item.revision) is None
    assert not s.service.active(TARGET)


def test_recheck_after_verification_and_worker_watermark(scenario):
    s = scenario

    def revoke(_target):
        s.grants.revoke("alice-client", s.token["access_token"])
        return "0" * 32 + ":0"

    service = SubscriptionService(s.runtime, WebhookTransport(), revoke, lambda _: True)
    with pytest.raises(InvalidGrant):
        s.subscribe(service=service)
    assert len(s.receiver.verifications) == 1 and not s.service.active(TARGET)


def test_lifetime_cannot_exceed_request_cap_or_issuing_grant(scenario, real_boundary):
    s = scenario
    for value in (False, -1, 0, 1.5, "1000"):
        with pytest.raises(InvalidRequest):
            s.subscribe(ttl=value)
    assert not s.receiver.requests
    now = real_boundary[-1]["now"]
    assert s.subscribe(ttl=1).expires_at == now + 0.001
    assert s.subscribe(ttl=10**15).expires_at == now + 86400
    with s.grants.store.connect() as db:
        db.execute("UPDATE grants SET expires=? WHERE id=?", (now + 5, s.alice.grant_id))
    assert s.subscribe().expires_at == now + 5
