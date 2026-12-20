"""Callback transport boundary exercised against a real, independent HTTPS receiver."""

import base64
import json
import threading
import traceback

import pytest

from auto_coder.management import event_callback
from auto_coder.management.event_callback import CallbackEndpointError, WebhookTransport, validate_callback_url, validate_signing_secret
from tests.management_event_receiver import event_receiver  # noqa: F401
from tests.management_event_receiver import PUBLIC_V4, PUBLIC_V6

EVENT = {
    "eventId": "evt_ready_1",
    "name": "pr.ci_ready",
    "timestamp": "2026-10-01T12:05:00Z",
    "data": {"repository": "owner/product", "pr_number": 7, "head_sha": "a" * 40},
    "cursor": None,
}
SUB = "sub_verified_1"


def _secret(raw: bytes) -> str:
    return "whsec_" + base64.b64encode(raw).decode()


def _reply(body: bytes) -> bytes:
    return b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body


def _verify(transport, receiver, principal=""):
    transport.verify(receiver.url, receiver.secret, SUB, principal=principal)


def _deliver(transport, receiver, **options):
    return transport.deliver(receiver.url, receiver.secret, SUB, EVENT, **options)


def test_real_receiver_checks_signed_challenge_and_event_without_proxy_or_credentials(event_receiver, monkeypatch, tmp_path):
    peer = event_receiver
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://user:private-password@127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("GITHUB_TOKEN", "controller-credential")
    key_log = tmp_path / "key-log"
    monkeypatch.setenv("SSLKEYLOGFILE", str(key_log))
    transport = WebhookTransport(clock=lambda: 1800000000.9)
    _verify(transport, peer)
    assert _deliver(transport, peer) == 200
    assert len(peer.requests) == 2
    assert peer.lookups == [("callback.example.net", 443)] * 2
    assert peer.attempts == [(PUBLIC_V4, 443)] * 2 and peer.sni == ["callback.example.net"] * 2
    challenge, event = peer.requests
    assert set(challenge.payload) == {"type", "challenge"} and challenge.payload["type"] == "verification"
    assert len(challenge.payload["challenge"]) >= 32
    assert challenge.headers["webhook-id"].startswith("msg_verification_")
    assert event.headers["webhook-id"] == event.payload["eventId"] == EVENT["eventId"]
    assert event.payload == EVENT
    for record in peer.requests:
        assert record.path == "/events/private-token?tag=one%2Ftwo"
        assert record.headers["host"] == "callback.example.net"
        assert record.headers["x-mcp-subscription-id"] == SUB
        assert record.headers["webhook-timestamp"] == "1800000000"
        assert record.headers["content-type"] == "application/json"
        assert record.headers["webhook-signature"].startswith("v1,") and record.signed_by(peer.secret)
        assert not record.signed_by(_secret(b"z" * 24))
        assert not {"authorization", "proxy-authorization", "cookie"} & record.headers.keys()
        assert peer.secret not in str(record.headers) and "controller-credential" not in str(record.headers)
        assert peer.secret.encode() not in record.body
    assert not key_log.exists()


def test_key_rotation_keeps_event_bytes_and_identity_but_renews_signatures(event_receiver):
    peer = event_receiver
    old, new = peer.secret, _secret(b"k" * 64)
    peer.keys = old, new
    now = [1800000000.0]
    transport = WebhookTransport(clock=lambda: now[0])
    _verify(transport, peer, "owner")
    peer.status = 503
    assert _deliver(transport, peer) == 503
    peer.status = 202
    now[0] += 5
    peer.secret = new
    _verify(transport, peer, "owner")
    assert len(peer.verifications) == 2
    assert peer.verifications[-1].signed_by(new) and not peer.verifications[-1].signed_by(old)
    rotation = {"previous_secret": old, "previous_until": now[0] + 60}
    assert _deliver(transport, peer, **rotation) == 202

    def refreshed_authority():
        now[0] += 60
        return True

    assert _deliver(transport, peer, before_send=refreshed_authority, **rotation) == 202
    first, both, after = peer.events
    assert first.body == both.body == after.body
    assert {entry.headers["webhook-id"] for entry in peer.events} == {EVENT["eventId"]}
    assert [entry.headers["webhook-timestamp"] for entry in peer.events] == ["1800000000", "1800000005", "1800000065"]
    assert [len(entry.headers["webhook-signature"].split(" ")) for entry in peer.events] == [1, 2, 1]
    assert first.signed_by(old) and not first.signed_by(new)
    assert both.signed_by(old) and both.signed_by(new)
    assert after.signed_by(new) and not after.signed_by(old)


def test_approval_cache_is_scoped_to_owner_url_subscription_key_and_time(event_receiver, monkeypatch):
    peer = event_receiver
    now = [1.0]
    monkeypatch.setattr(event_callback, "monotonic", lambda: now[0])
    transport = WebhookTransport()
    _verify(transport, peer, "first")
    _verify(transport, peer, "first")
    assert len(peer.requests) == 1
    _verify(transport, peer, "second")
    now[0] += 60
    _verify(transport, peer, "first")
    peer.url += "&another=true"
    _verify(transport, peer, "first")
    transport.verify(peer.url, peer.secret, "sub_other", principal="first")
    assert len(peer.verifications) == 5
    assert len({record.payload["challenge"] for record in peer.verifications}) == 5
    assert len({record.headers["webhook-id"] for record in peer.verifications}) == 5


def test_replayed_challenge_or_duplicate_fields_never_create_positive_cache(event_receiver):
    peer = event_receiver
    transport = WebhookTransport()
    _verify(transport, peer)
    prior = peer.verifications[0].payload["challenge"]
    peer.respond = lambda _: _reply(json.dumps({"challenge": prior}).encode())
    with pytest.raises(CallbackEndpointError, match="challenge_failed"):
        _verify(transport, peer, "owner")
    peer.respond = lambda request: _reply(('{"challenge":"wrong","challenge":"' + request.payload["challenge"] + '"}').encode())
    with pytest.raises(CallbackEndpointError, match="challenge_failed"):
        _verify(transport, peer, "owner")
    peer.respond = None
    _verify(transport, peer, "owner")
    assert len(peer.verifications) == 4 and not peer.events


def test_matching_challenge_after_deadline_is_rejected(event_receiver, monkeypatch):
    peer = event_receiver
    now = [1.0]
    monkeypatch.setattr(event_callback, "monotonic", lambda: now[0])

    def expired(request):
        now[0] += 11
        return _reply(json.dumps({"challenge": request.payload["challenge"]}).encode())

    peer.respond = expired
    with pytest.raises(CallbackEndpointError, match="timeout") as failure:
        _verify(WebhookTransport(), peer)
    assert failure.value.code == -32015 and not peer.events


@pytest.mark.parametrize("status", [400, 410, 413, 429, 503])
def test_non_success_cannot_verify_and_event_status_is_not_retried(event_receiver, status):
    peer = event_receiver
    peer.status = status
    transport = WebhookTransport()
    with pytest.raises(CallbackEndpointError, match="challenge_failed"):
        _verify(transport, peer, "owner")
    assert not peer.events
    peer.status = 200
    _verify(transport, peer, "owner")
    peer.status = status
    assert _deliver(transport, peer) == status
    assert len(peer.verifications) == 2 and len(peer.events) == 1


@pytest.mark.parametrize("delivery", [False, True])
def test_redirect_has_no_second_connection_or_credential_disclosure(event_receiver, delivery):
    peer = event_receiver
    transport = WebhookTransport()
    peer.respond = lambda _: b"HTTP/1.1 307 Temporary Redirect\r\nLocation: https://127.0.0.1/never\r\nContent-Length: 0\r\n\r\n"
    with pytest.raises(CallbackEndpointError, match="redirect"):
        (_deliver if delivery else _verify)(transport, peer)
    assert len(peer.attempts) == len(peer.lookups) == len(peer.requests) == 1


def test_arbitrary_endpoint_strings_and_private_literals_never_resolve_or_dial(event_receiver):
    peer = event_receiver
    transport = WebhookTransport()
    for url in (
        "http://receiver.example.net",
        "https:relative",
        "https://",
        "https://localhost",
        "https://management.internal",
        "https://worker.local/",
        "https://12345678",
        "https://0x7f000001",
        "https://0177.0.0.1",
        "https://127.1",
        "https://127.0.0.1",
        "https://[::1]",
        "https://[::ffff:127.0.0.1]",
        "https://[fe80::1%25eth0]",
        "https://[2606:4700:4700::1111]other.com/",
        "https://user:password@receiver.example.net",
        "https://@receiver.example.net",
        "https://receiver.example.net#fragment",
        "https://receiver.example.net/#",
        "https://receiver.example.net\\anything",
        "https://receiver.example.net:65536/",
        "https://receiver.example.net:/",
        "https://receiver.example.net:0/",
        "https://receiver.example.net/\r\nX-Forged: 1",
        " https://receiver.example.net",
        "https://receiver.example.net/%xz",
        "https://receiver.example.net/" + "a" * 8200,
    ):
        with pytest.raises(CallbackEndpointError):
            validate_callback_url(url)
        with pytest.raises(CallbackEndpointError):
            transport.verify(url, peer.secret, SUB)
        with pytest.raises(CallbackEndpointError):
            transport.deliver(url, peer.secret, SUB, EVENT)
    assert peer.attempts == peer.lookups == []


def test_signing_secret_is_canonical_base64_with_exact_bounds_and_rotation_is_limited(event_receiver):
    peer = event_receiver
    transport = WebhookTransport(clock=lambda: 1000.0)
    for size in (24, 25, 32, 63, 64):
        validate_signing_secret(_secret(b"a" * size))
    for secret in ("", "whsec_", _secret(b"a" * 23), _secret(b"a" * 65), "wrong_" + "a" * 32, "whsec_" + "_" * 32, "whsec_" + "x" * 33, "whsec_" + "x" * 32 + "==", peer.secret + "\n"):
        with pytest.raises(CallbackEndpointError, match="invalid_secret"):
            validate_signing_secret(secret)
        with pytest.raises(CallbackEndpointError, match="invalid_secret"):
            transport.verify(peer.url, secret, SUB)
        with pytest.raises(CallbackEndpointError, match="invalid_secret"):
            transport.deliver(peer.url, secret, SUB, EVENT)
    for options in ({"previous_secret": peer.secret}, {"previous_until": 1050}, {"previous_secret": "invalid", "previous_until": 1050}, {"previous_secret": peer.secret, "previous_until": 1301}, {"previous_secret": peer.secret, "previous_until": float("nan")}):
        with pytest.raises(CallbackEndpointError):
            _deliver(transport, peer, **options)
    assert peer.attempts == peer.lookups == []


def test_every_dns_answer_must_be_public_before_a_socket_opens(event_receiver):
    peer = event_receiver
    transport = WebhookTransport()
    forbidden = (
        "0.0.0.0",
        "10.0.0.4",
        "100.64.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "172.18.0.1",
        "192.0.0.9",
        "192.0.2.1",
        "192.88.99.1",
        "192.168.0.1",
        "198.18.0.1",
        "198.51.100.1",
        "203.0.113.1",
        "224.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::ffff:10.0.0.1",
        "64:ff9b::a00:1",
        "2001::1",
        "2001:db8::1",
        "2002:0a00::1",
        "3fff::1",
        "fc00::1",
        "fe80::1",
        "ff02::1",
    )
    for denied in forbidden:
        peer.addresses = (PUBLIC_V4, denied)
        with pytest.raises(CallbackEndpointError, match="forbidden_destination"):
            _verify(transport, peer)
    assert len(peer.lookups) == len(forbidden) and not peer.attempts
    peer.addresses = ()
    with pytest.raises(CallbackEndpointError, match="resolution_failed"):
        _verify(transport, peer)
    assert not peer.attempts


def test_rebinding_after_verification_and_retry_never_connects_to_private_peer(event_receiver):
    peer = event_receiver
    transport = WebhookTransport()
    _verify(transport, peer, "owner")
    peer.status = 503
    assert _deliver(transport, peer) == 503
    peer.addresses = ("127.0.0.1",)
    with pytest.raises(CallbackEndpointError, match="forbidden_destination"):
        _deliver(transport, peer)
    assert len(peer.lookups) == 3 and len(peer.attempts) == len(peer.requests) == 2
    peer.addresses = (PUBLIC_V6,)
    peer.status = 200
    assert _deliver(transport, peer) == 200
    assert peer.attempts[-1] == (PUBLIC_V6, 443)


def test_socket_peer_and_tls_hostname_must_match_without_redirect_or_proxy_fallback(event_receiver):
    peer = event_receiver
    transport = WebhookTransport()
    peer.reported_peer = "127.0.0.1"
    with pytest.raises(CallbackEndpointError, match="forbidden_destination"):
        _verify(transport, peer)
    assert not peer.sni
    peer.reported_peer = None
    peer.url = "https://mismatched.example.net:8443/callback"
    with pytest.raises(CallbackEndpointError, match="tls_failed"):
        _verify(transport, peer)
    with pytest.raises(CallbackEndpointError, match="tls_failed"):
        _deliver(transport, peer)
    assert peer.sni == ["mismatched.example.net"] * 2 and peer.attempts[-2:] == [(PUBLIC_V4, 8443)] * 2
    assert not peer.requests


def test_untrusted_certificate_is_refused_before_any_post(event_receiver, monkeypatch):
    peer = event_receiver
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(CallbackEndpointError, match="tls_failed"):
        _verify(WebhookTransport(), peer)
    assert peer.attempts == [(PUBLIC_V4, 443)]
    assert not peer.requests


@pytest.mark.parametrize("address,authority", [(PUBLIC_V4, PUBLIC_V4), (PUBLIC_V6, f"[{PUBLIC_V6}]")])
def test_explicit_public_address_preserves_certificate_identity_and_port(event_receiver, address, authority):
    peer = event_receiver
    peer.url = "https://" + authority + ":9443?destination=one"
    _verify(WebhookTransport(), peer)
    assert peer.lookups == [] and peer.attempts == [(address, 9443)]
    assert peer.requests[0].headers["host"] == authority + ":9443"
    assert peer.requests[0].path == "/?destination=one"


def test_payload_limit_counts_complete_utf8_body_and_signs_those_same_bytes(event_receiver):
    peer = event_receiver
    transport = WebhookTransport()

    def send(text):
        return transport.deliver(peer.url, peer.secret, SUB, {**EVENT, "data": {"text": text}})

    assert send("") == 200
    available = 262144 - len(peer.events[0].body)
    text = "é" * (available // 2) + "x" * (available % 2)
    assert send(text) == 200
    request = peer.events[-1]
    assert len(request.body) == int(request.headers["content-length"]) == 262144
    assert text.encode() in request.body and request.signed_by(peer.secret)
    with pytest.raises(CallbackEndpointError, match="invalid_event"):
        send(text + "x")
    assert len(peer.attempts) == len(peer.events) == 2


def test_event_body_and_header_injections_rejected_before_resolution(event_receiver):
    peer = event_receiver
    transport = WebhookTransport()
    for invalid in (
        [EVENT],
        list(EVENT.items()),
        {},
        {**EVENT, "type": "verification"},
        {**EVENT, "timestamp": "2026-12-20T11:00:00"},
        {**EVENT, "eventId": ""},
        {**EVENT, "eventId": "evt\r\nInjected:header"},
        {**EVENT, "data": [{"one": 1}, {"two": 2}]},
        {**EVENT, "data": {"count": float("inf")}},
        {**EVENT, "data": {"text": "\ud800"}},
        {**EVENT, "cursor": "history"},
    ):
        with pytest.raises(CallbackEndpointError, match="invalid_event"):
            transport.deliver(peer.url, peer.secret, SUB, invalid)
    for invalid_id in ("", "a\nB", "a\t", "a\x00b"):
        with pytest.raises(CallbackEndpointError, match="invalid_subscription"):
            transport.verify(peer.url, peer.secret, invalid_id)
        with pytest.raises(CallbackEndpointError, match="invalid_subscription"):
            transport.deliver(peer.url, peer.secret, invalid_id, EVENT)
    assert not peer.attempts and not peer.lookups


def test_verification_bounds_headers_chunk_framing_and_echo_even_without_content_length(event_receiver):
    peer = event_receiver
    transport = WebhookTransport()
    for reply in (
        b"HTTP/1.1 200 OK\r\nContent-Length: 4097\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nX-Oversized: " + b"x" * 32768 + b"\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1001\r\n" + b"z" * 4097 + b"\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n\r\n" + b"z" * 4097,
        b"HTTP/1.1 100 Continue\r\n\r\n" * 1400,
    ):
        peer.respond = lambda _, wire=reply: wire
        with pytest.raises(CallbackEndpointError, match="response_too_large"):
            _verify(transport, peer)
    assert len(peer.attempts) == len(peer.verifications) == 5


@pytest.mark.parametrize("status", [204, 410, 413])
def test_event_status_not_overridden_by_an_unbounded_response_body(event_receiver, status):
    peer = event_receiver
    peer.respond = lambda _: f"HTTP/1.1 {status} Event\r\nContent-Length: 99999999\r\n\r\n".encode()
    assert _deliver(WebhookTransport(), peer) == status
    assert len(peer.events) == 1


def test_actual_response_timeout_is_bounded_and_never_cached(event_receiver, monkeypatch):
    peer = event_receiver
    transport = WebhookTransport()
    finish = threading.Event()

    def stall(_):
        finish.wait(timeout=5)
        return b""

    peer.respond = stall
    try:
        with monkeypatch.context() as patch:
            patch.setattr(event_callback, "_TIMEOUT", 0.5)
            with pytest.raises(CallbackEndpointError, match="timeout"):
                _verify(transport, peer, "owner")
    finally:
        finish.set()
    assert len(peer.requests) == 1
    peer.respond = None
    _verify(transport, peer, "owner")
    assert len(peer.requests) == 2


def test_stalled_resolver_can_never_make_a_late_connection(event_receiver, monkeypatch):
    peer = event_receiver
    release, resolved = threading.Event(), threading.Event()

    def blocked(*args, **kwargs):
        release.wait(timeout=5)
        result = peer.lookup(*args, **kwargs)
        resolved.set()
        return result

    monkeypatch.setattr(event_callback.socket, "getaddrinfo", blocked)
    monkeypatch.setattr(event_callback, "_TIMEOUT", 0.25)
    try:
        with pytest.raises(CallbackEndpointError, match="timeout"):
            _verify(WebhookTransport(), peer)
    finally:
        release.set()
    assert resolved.wait(timeout=5)
    assert peer.lookups == [("callback.example.net", 443)] and not peer.attempts


def test_final_authority_failure_or_expired_deadline_sends_nothing_after_tls(event_receiver, monkeypatch):
    peer = event_receiver
    now = [1.0]
    monkeypatch.setattr(event_callback, "monotonic", lambda: now[0])
    transport = WebhookTransport()
    observations = []

    def blocked():
        observations.append(len(peer.sni))
        return False

    def late():
        observations.append(len(peer.sni))
        now[0] += 11
        return True

    with pytest.raises(CallbackEndpointError, match="authorization_failed"):
        _deliver(transport, peer, before_send=blocked)
    with pytest.raises(CallbackEndpointError, match="timeout"):
        _deliver(transport, peer, before_send=late)
    assert observations == [1, 2]
    assert len(peer.attempts) == 2 and not peer.requests


def test_error_text_and_logs_exclude_credentials_url_and_untrusted_peer_data(event_receiver, caplog, capsys):
    peer = event_receiver
    transport = WebhookTransport()
    sensitive = (peer.url, peer.secret, "private-token", "malformed-private-output", "controller-credential", EVENT["eventId"])

    def revoked():
        raise RuntimeError(" ".join(sensitive))

    peer.respond = lambda _: b"malformed-private-output\r\n\r\n"
    with pytest.raises(CallbackEndpointError, match="invalid_response") as echo:
        _verify(transport, peer)
    with pytest.raises(CallbackEndpointError, match="authorization_failed") as authorization:
        _deliver(transport, peer, before_send=revoked)
    with pytest.raises(CallbackEndpointError, match="invalid_url") as endpoint:
        transport.verify(peer.url + "#", peer.secret, SUB)
    with pytest.raises(CallbackEndpointError, match="invalid_secret") as key:
        transport.verify(peer.url, peer.secret + "x", SUB)
    captured = capsys.readouterr()
    text = captured.out + captured.err + caplog.text
    for error in (echo, authorization, endpoint, key):
        assert error.value.code == -32015
        text += str(error.value) + repr(error.value) + "".join(traceback.format_exception(error.value))
    assert all(value not in text for value in sensitive)


def test_changed_key_needs_a_fresh_echo_even_when_returning_to_a_recent_key(event_receiver):
    peer = event_receiver
    old, new = peer.secret, _secret(b"q" * 24)
    peer.keys = old, new
    transport = WebhookTransport()
    for key in (old, new, old):
        transport.verify(peer.url, key, SUB, principal="one-owner")
    assert len(peer.verifications) == 3
    assert all(record.signed_by(key) for record, key in zip(peer.requests, (old, new, old), strict=True))


def test_dns_errors_are_categorical_and_socket_fallback_uses_the_same_validated_answers(event_receiver, monkeypatch):
    peer = event_receiver
    transport = WebhookTransport()

    def timeout(*args, **kwargs):
        raise TimeoutError("resolver diagnostic with a private hostname")

    with monkeypatch.context() as patch:
        patch.setattr(event_callback.socket, "getaddrinfo", timeout)
        with pytest.raises(CallbackEndpointError, match="timeout") as failure:
            _verify(transport, peer)
        assert "private hostname" not in str(failure.value)
        assert not peer.attempts
    peer.addresses = (PUBLIC_V6, PUBLIC_V4)
    connect = event_callback.socket.socket.connect

    def unreachable_v6(sock, destination):
        if destination[0] == PUBLIC_V6:
            peer.attempts.append(destination)
            raise OSError("No route")
        return connect(sock, destination)

    monkeypatch.setattr(event_callback.socket.socket, "connect", unreachable_v6)
    _verify(transport, peer)
    assert peer.lookups == [("callback.example.net", 443)]
    assert peer.attempts == [(PUBLIC_V6, 443), (PUBLIC_V4, 443)]
    assert len(peer.verifications) == 1
