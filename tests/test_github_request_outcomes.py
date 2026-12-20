from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

import httpx
import pytest

from auto_coder.adversarial_validator import AdversarialValidationResult
from auto_coder.github_app_reviewer import GitHubAppReviewer, ReviewerAppConfig
from auto_coder.logger_config import setup_logger
from auto_coder.util.gh_cache import GitHubClient, InvalidOpenEntitiesObservation, OpenGitHubEntities, get_ghapi_client
from auto_coder.util.github_request_outcome import (
    DeliveryCertainty,
    DiagnosticTransport,
    GitHubApiOutcome,
    GitHubRequestError,
    GitHubRequestRefused,
    RequestProvenance,
    classify_response,
    configure_github_request_boundary,
    github_http_client,
    response_metadata,
)


class _RaisingStream(httpx.SyncByteStream):
    """A response body stream that fails mid-read, after headers arrive."""

    def __iter__(self):
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    def close(self) -> None:
        pass


@pytest.mark.parametrize("response_kind", ["not-list", "entity", "created-at", "json", "pagination-cycle", "available"])
def test_strict_open_entities_types_only_rejected_observations(monkeypatch, response_kind):
    def request(method, url, **kwargs):
        payload = {"not-list": {}, "entity": [{"number": "1"}], "created-at": [{"number": 1, "created_at": 7}]}.get(response_kind, [])
        headers = {"Link": f'<{url}>; rel="next"'} if response_kind == "pagination-cycle" else {}
        if response_kind == "json":
            return httpx.Response(200, content=b"{raw-response-canary", request=httpx.Request(method, url))
        return httpx.Response(200, json=payload, headers=headers, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", request)
    client = GitHubClient("token")
    if response_kind == "available":
        assert client.get_open_entities_strict("owner/repo") == OpenGitHubEntities()
    else:
        with pytest.raises(InvalidOpenEntitiesObservation) as caught:
            client.get_open_entities_strict("owner/repo")
        assert "raw-response-canary" not in str(caught.value)


def test_process_boundary_refuses_distinct_production_credentials_without_a_send(tmp_path, monkeypatch):
    """Controller and reviewer-App credentials both reach one seam."""
    sent = []

    def forbidden_send(self, request):
        sent.append(request)
        return httpx.Response(500, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden_send)
    monkeypatch.setattr("auto_coder.github_app_reviewer.jwt.encode", lambda *args, **kwargs: "reviewer-jwt")
    key = tmp_path / "reviewer.pem"
    key.write_text("private", encoding="utf-8")
    observations = []
    configure_github_request_boundary(lambda context: False, observations.append)
    try:
        with pytest.raises(GitHubRequestRefused):
            GitHubClient("ordinary-token").get_issue_dispatch_snapshot_strict("acme/widgets", 1)

        reviewer = GitHubAppReviewer(ReviewerAppConfig("123", private_key_path=key))
        assert reviewer.publish("acme/widgets", 2, "sha", AdversarialValidationResult(result="PASS")).success is False
    finally:
        configure_github_request_boundary()

    assert sent == []
    assert len(observations) == 2
    assert {item.context.subsystem for item in observations} == {
        "controller-issue-read",
        "reviewer-app",
    }
    assert all(item.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT for item in observations)


def _client(handler, **kwargs):
    transport = DiagnosticTransport(httpx.MockTransport(handler), **kwargs)
    return httpx.Client(transport=transport)


@pytest.mark.parametrize(
    ("status", "headers", "body", "expected"),
    [
        (403, {"X-RateLimit-Remaining": "0"}, {"message": "forbidden"}, GitHubApiOutcome.PRIMARY_THROTTLED),
        (403, {"x-ratelimit-remaining": "2", "Retry-After": "3"}, {"message": "wait"}, GitHubApiOutcome.SECONDARY_THROTTLED),
        (403, {}, {"message": "ABUSE DETECTION mechanism"}, GitHubApiOutcome.SECONDARY_THROTTLED),
        (403, {}, {"message": "Resource forbidden"}, GitHubApiOutcome.FORBIDDEN),
        (401, {}, {}, GitHubApiOutcome.AUTHENTICATION_FAILURE),
        (429, {}, {}, GitHubApiOutcome.THROTTLED),
        (503, {"Retry-After": "60"}, {"errors": [{"message": "upstream unavailable"}]}, GitHubApiOutcome.REMOTE_ERROR),
        (503, {"X-RateLimit-Remaining": "0"}, {"errors": [{"type": "RATE_LIMITED"}]}, GitHubApiOutcome.REMOTE_ERROR),
        (404, {"Retry-After": "60", "X-RateLimit-Remaining": "0"}, {"errors": [{"message": "not found"}]}, GitHubApiOutcome.REMOTE_ERROR),
        (403, {"Retry-After": "60"}, {"errors": [{"message": "limit"}]}, GitHubApiOutcome.SECONDARY_THROTTLED),
        (429, {"X-RateLimit-Remaining": "0"}, {"errors": [{"message": "limit"}]}, GitHubApiOutcome.PRIMARY_THROTTLED),
    ],
)
def test_production_ghapi_rest_classifies_response(status, headers, body, expected):
    observations = []

    def handler(request):
        return httpx.Response(status, headers=headers, json=body, request=request)

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=_client(handler)):
        api = get_ghapi_client("known-token", observation_hook=observations.append)
        with pytest.raises(GitHubRequestError) as caught:
            api("/repos/acme/widgets/issues/17/comments", verb="POST", data={"body": "secret"})

    assert caught.value.outcome.classification is expected
    assert caught.value.outcome.context.repository == "acme/widgets"
    assert observations[-1].classification is expected


@pytest.mark.parametrize(
    ("headers", "error", "expected"),
    [
        ({}, {"type": "RATE_LIMITED"}, GitHubApiOutcome.THROTTLED),
        ({}, {"extensions": {"code": "RATE_LIMITED"}}, GitHubApiOutcome.THROTTLED),
        ({"Retry-After": "60"}, {"message": "wait"}, GitHubApiOutcome.SECONDARY_THROTTLED),
        ({}, {"message": "secondary rate limit"}, GitHubApiOutcome.SECONDARY_THROTTLED),
        ({"X-RateLimit-Remaining": "0"}, {"message": "limit"}, GitHubApiOutcome.PRIMARY_THROTTLED),
    ],
)
def test_successful_graphql_http_response_retains_real_throttle(headers, error, expected):
    def handler(request):
        return httpx.Response(200, headers=headers, json={"data": {}, "errors": [error]}, request=request)

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=_client(handler)):
        with pytest.raises(GitHubRequestError) as caught:
            get_ghapi_client("token")("/graphql", verb="POST", data={"query": "mutation X { x }"})
    assert caught.value.outcome.classification is expected


def test_graphql_partial_data_never_erases_structured_error():
    def handler(request):
        return httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "0", "x-github-request-id": "REQ-1"},
            json={"data": {"addComment": {"id": "partial"}}, "errors": [{"type": "RATE_LIMITED", "message": "limit"}]},
            request=request,
        )

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=_client(handler)):
        with pytest.raises(GitHubRequestError) as caught:
            get_ghapi_client("token")("/graphql", verb="POST", data={"query": "mutation X { x }"})

    outcome = caught.value.outcome
    assert outcome.classification is GitHubApiOutcome.PRIMARY_THROTTLED
    assert outcome.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
    assert outcome.metadata.github_request_id == "REQ-1"


def test_header_parsing_rejects_invalid_values_and_accepts_http_date():
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True)
    metadata = response_metadata(
        {
            "Retry-After": future,
            "X-RateLimit-Limit": "nan",
            "X-RateLimit-Remaining": "-1",
            "X-RateLimit-Used": "2.5",
            "X-RateLimit-Reset": "inf",
        }
    )
    assert metadata.retry_after_seconds is not None and 0 <= metadata.retry_after_seconds <= 60
    assert metadata.rate_limit_limit is None
    assert metadata.rate_limit_remaining is None
    assert metadata.rate_limit_used is None
    assert metadata.rate_limit_reset is None
    assert classify_response(403, metadata) is GitHubApiOutcome.SECONDARY_THROTTLED


def test_admission_refusal_is_definitely_not_sent():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(204, request=request)

    client = _client(handler, admission_hook=lambda context: False)
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=client):
        with pytest.raises(GitHubRequestRefused) as caught:
            get_ghapi_client("token", admission_hook=lambda context: False)("/repos/acme/widgets/issues/1/comments", verb="POST", data={"body": "x"})
    assert sent == []
    assert caught.value.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT


def test_timeout_is_indeterminate_and_secret_safe(tmp_path):
    console = io.StringIO()
    log_file = tmp_path / "github.log"
    setup_logger(stream=console, log_file=str(log_file))

    def handler(request):
        raise httpx.ReadTimeout(f"token=SENSITIVE request={request.url} Authorization: Bearer SENSITIVE")

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=_client(handler)):
        with pytest.raises(GitHubRequestError) as caught:
            get_ghapi_client("SENSITIVE")("/repos/acme/widgets/issues?signature=SIGNED", verb="POST", data={"secret": "BODYSECRET"})

    assert caught.value.outcome.delivery is DeliveryCertainty.INDETERMINATE
    rendered = console.getvalue() + log_file.read_text()
    assert "SENSITIVE" not in rendered
    assert "SIGNED" not in rendered
    assert "BODYSECRET" not in rendered


def test_body_read_failure_finalizes_instead_of_stranding_occupancy():
    """AS-003/REQ-004: a body-read failure inside the response hook must still
    deliver a terminal, non-fabricated observation and must not automatically
    resend the request."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"x-ratelimit-remaining": "5"}, stream=_RaisingStream(), request=request)

    observations = []
    sent = []

    def counting_handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    with github_http_client(
        subsystem="controller-strict",
        transport=httpx.MockTransport(counting_handler),
        observation_hook=observations.append,
    ) as client:
        with pytest.raises(httpx.RemoteProtocolError):
            client.get("https://api.github.com/repos/acme/widgets")

    assert len(sent) == 1
    assert len(observations) == 1
    outcome = observations[0]
    assert outcome.status == 200
    assert outcome.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
    assert outcome.provenance is RequestProvenance.NETWORK
    assert outcome.metadata.rate_limit_remaining == 5
    assert outcome.classification is GitHubApiOutcome.SUCCESS


def test_success_payload_is_preserved_and_cache_result_is_separate():
    request = httpx.Request("GET", "https://api.github.com/repos/acme/widgets")
    response = httpx.Response(200, json={"private": "application payload"}, request=request)
    observations = []
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=httpx.Client(transport=httpx.MockTransport(lambda _: response))):
        result = get_ghapi_client("token", observation_hook=observations.append)("/repos/acme/widgets")
    assert result == {"private": "application payload"}
    assert observations[-1].provenance is RequestProvenance.LOCAL_CACHE


@pytest.mark.parametrize("failure", ["none", "body", "transport"])
def test_late_bound_auth_transport_keeps_each_attempt_observation_pair(failure):
    from auto_coder.util.github_request_outcome import configure_github_request_boundary, instrument_github_client

    admitted, observed, later_observed, sent = [], [], [], []

    def handler(request):
        sent.append(request.url.path)
        # Reconfiguration during a send must not strand the admitting governor.
        configure_github_request_boundary(lambda context: False, later_observed.append)
        if failure == "transport":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if failure == "body":
            return httpx.Response(200, stream=_RaisingStream())
        return httpx.Response(200, json={"id": 123})

    client = instrument_github_client(httpx.Client(transport=httpx.MockTransport(handler)), subsystem="controller-auth", resolve_boundary_at_send=True)
    configure_github_request_boundary(lambda context: admitted.append(context) or True, observed.append)
    try:
        if failure == "none":
            assert client.get("https://api.github.com/app").json() == {"id": 123}
        else:
            expected_error = GitHubRequestError if failure == "transport" else httpx.RemoteProtocolError
            with pytest.raises(expected_error):
                client.get("https://api.github.com/app")
        assert sent == ["/app"]
        assert len(admitted) == len(observed) == 1
        assert observed[0].context.attempt_id == admitted[0].attempt_id
        assert observed[0].delivery is (DeliveryCertainty.INDETERMINATE if failure == "transport" else DeliveryCertainty.HTTP_RESPONSE_RECEIVED)
        assert later_observed == []
        with pytest.raises(GitHubRequestRefused):
            client.get("https://api.github.com/app")
        assert sent == ["/app"]
        assert len(later_observed) == 1
        assert later_observed[0].delivery is DeliveryCertainty.DEFINITELY_NOT_SENT
    finally:
        client.close()
        configure_github_request_boundary()


def test_interrupted_startup_body_preserves_governor_evidence(monkeypatch):
    import asyncio

    from auto_coder.util.github_request_outcome import cancel_github_reads_when

    events = []
    observations = []

    class HeldBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            events.append("body")
            yield b"{"
            await asyncio.wait_for(asyncio.Event().wait(), timeout=2)

        async def aclose(self):
            events.append("closed")

    class Peer(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            events.append("send")
            return httpx.Response(429, headers={"Retry-After": "90"}, stream=HeldBody())

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Peer)
    with github_http_client(subsystem="controller-strict", observation_hook=observations.append) as client:
        with cancel_github_reads_when(lambda _: "body" in events, interrupt_in_flight=True):
            with pytest.raises(GitHubRequestError) as caught:
                client.get("https://api.github.com/repos/acme/widgets")
    assert events == ["send", "body", "closed"]
    assert observations == [caught.value.outcome]
    assert observations[0].status == 429
    assert observations[0].delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
    assert observations[0].metadata.retry_after_seconds == 90


def test_startup_drain_after_admission_releases_only_unsent_read():
    from auto_coder.util.github_request_outcome import GitHubReadCancelled, cancel_github_reads_when

    admitted = []
    observed = []
    sent = []

    def send(request):
        sent.append(request.method)
        return httpx.Response(200, json={})

    with github_http_client(subsystem="controller-strict", transport=httpx.MockTransport(send), admission_hook=admitted.append, observation_hook=observed.append) as client:
        with cancel_github_reads_when(lambda _: bool(admitted), interrupt_in_flight=True):
            with pytest.raises(GitHubReadCancelled):
                client.get("https://api.github.com/repos/acme/widgets")
            client.patch("https://api.github.com/repos/acme/widgets/issues/1", json={"state": "closed"})
        client.get("https://api.github.com/repos/acme/widgets")
    assert sent == ["PATCH", "GET"]
    assert [item.context.attempt_id for item in observed] == [item.attempt_id for item in admitted]
    assert [item.delivery for item in observed] == [DeliveryCertainty.DEFINITELY_NOT_SENT, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, DeliveryCertainty.HTTP_RESPONSE_RECEIVED]


@pytest.mark.parametrize("use_mount", [False, True])
def test_startup_auth_only_interrupts_owned_direct_reads(monkeypatch, use_mount):
    from auto_coder.util.github_request_outcome import cancel_github_reads_when, instrument_github_client

    sent, admitted, observed, later = [], [], [], []

    def sync_send(self, request):
        sent.append(("sync", request.method))
        return httpx.Response(200, json={})

    async def async_send(self, request):
        sent.append(("async", request.method))
        configure_github_request_boundary(None, later.append)
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync_send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_send)

    # A supplied adapter, even an HTTPTransport, may carry its own TLS policy.
    def mounted(request):
        sent.append(("mounted", request.method))
        return httpx.Response(200, json={})

    supplied = httpx.Client(transport=httpx.HTTPTransport(), mounts={"https://api.github.com": httpx.MockTransport(mounted)} if use_mount else None)
    with instrument_github_client(None, subsystem="controller-auth", resolve_boundary_at_send=True) as owned, instrument_github_client(supplied, subsystem="controller-auth", resolve_boundary_at_send=True) as custom:
        try:
            configure_github_request_boundary(admitted.append, observed.append)
            with cancel_github_reads_when(lambda _: False, interrupt_in_flight=True):
                owned.get("https://api.github.com/app")
                owned.post("https://api.github.com/app/installations/456/access_tokens")
                custom.get("https://api.github.com/app")
            owned.get("https://api.github.com/app")
        finally:
            configure_github_request_boundary()
    assert sent == [("async", "GET"), ("sync", "POST"), ("mounted" if use_mount else "sync", "GET"), ("sync", "GET")]
    assert len(admitted) == len(observed) == 1
    assert admitted[0].attempt_id == observed[0].context.attempt_id
    assert [event.context.kind for event in later] == ["mutation", "read", "read"]


@pytest.mark.parametrize("drain", [False, True])
def test_startup_system_resolver_preserves_arguments_and_cannot_resume_after_drain(monkeypatch, drain):
    import asyncio
    import socket
    import threading

    from auto_coder.util.github_request_outcome import cancel_github_reads_when

    entered, release = threading.Event(), threading.Event()
    lookups, workers, continued = [], [], []
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))]

    def lookup(*args):
        lookups.append(args)
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(3)
        return addresses

    async def send(self, request):
        result = await asyncio.get_running_loop().getaddrinfo(b"fixture.invalid", 443, family=socket.AF_INET, type=socket.SOCK_STREAM, proto=6, flags=socket.AI_ADDRCONFIG)
        continued.append(result)
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

    monkeypatch.setattr(asyncio, "new_event_loop", asyncio.SelectorEventLoop)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    if not drain:
        release.set()
    try:
        with github_http_client(subsystem="controller-strict") as client, cancel_github_reads_when(lambda _: drain and entered.is_set(), interrupt_in_flight=True):
            if drain:
                with pytest.raises(GitHubRequestError) as failure:
                    client.get("https://api.github.com/app")
                assert failure.value.outcome.delivery is DeliveryCertainty.INDETERMINATE
                assert workers[0].is_alive()
            else:
                assert client.get("https://api.github.com/app").status_code == 200
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=2)
            assert not worker.is_alive()
    assert lookups == [(b"fixture.invalid", 443, socket.AF_INET, socket.SOCK_STREAM, 6, socket.AI_ADDRCONFIG)]
    assert continued == ([] if drain else [addresses])


@pytest.mark.parametrize("route", ["held", "proxy", "excluded", "forward"])
def test_startup_environment_proxy_route(monkeypatch, route):
    import asyncio
    import ssl

    import httpcore

    from auto_coder.util.github_request_outcome import cancel_github_reads_when, instrument_github_client

    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    variable = "HTTP_PROXY" if route == "forward" else "HTTPS_PROXY"
    monkeypatch.setenv(variable, "http://127.0.0.1:8123")
    if route == "excluded":
        monkeypatch.setenv("NO_PROXY", "127.0.0.2")
    connections, writes, tls, observed, admitted = [], [], [], [], []
    origin = "http://127.0.0.2" if route == "forward" else "https://127.0.0.2"
    draining = False
    cancelled = False

    class Stream(httpcore.AsyncMockStream):
        async def write(self, buffer, timeout=None):
            if buffer:
                writes.append(buffer.splitlines()[0])

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            tls.append((server_hostname, ssl_context.verify_mode, ssl_context.check_hostname))
            return self

        async def read(self, max_bytes, timeout=None):
            nonlocal draining, cancelled
            if route == "held":
                draining = True
                try:
                    await asyncio.wait_for(asyncio.Event().wait(), 2)
                except asyncio.CancelledError:
                    cancelled = True
                    raise
            return await super().read(max_bytes, timeout)

    async def connect(self, host, port, **kwargs):
        connections.append(("async", host, port))
        replies = [b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"]
        if port == 8123 and route != "forward":
            replies.insert(0, b"HTTP/1.1 200 Connection established\r\n\r\n")
        return Stream(replies)

    def sync_connect(self, host, port, **kwargs):
        connections.append(("sync", host, port))
        raise httpcore.ConnectError("synchronous route")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", sync_connect)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    with instrument_github_client(None, subsystem="controller-auth", api_origin=origin, resolve_boundary_at_send=True) as client:
        monkeypatch.setenv(variable, "http://127.0.0.1:8124")
        configure_github_request_boundary(admitted.append, observed.append)
        try:
            with cancel_github_reads_when(lambda _: draining, interrupt_in_flight=True):
                url = origin + "/repos/org/changes/installation"
                if route == "held":
                    with pytest.raises(GitHubRequestError):
                        client.get(url)
                else:
                    assert client.get(url).json() == {}
        finally:
            configure_github_request_boundary()
    assert connections == ([("async", "127.0.0.2", 443)] if route == "excluded" else [("async", "127.0.0.1", 8123)])
    assert len(admitted) == len(observed) == 1
    assert admitted[0].attempt_id == observed[0].context.attempt_id
    expected = [] if route == "excluded" else [b"CONNECT 127.0.0.2:443 HTTP/1.1"]
    if route == "held":
        assert cancelled and observed[0].delivery is DeliveryCertainty.INDETERMINATE
    elif route == "forward":
        expected = [b"GET http://127.0.0.2/repos/org/changes/installation HTTP/1.1"]
    else:
        assert tls == [("127.0.0.2", ssl.CERT_REQUIRED, True)]
        expected.append(b"GET /repos/org/changes/installation HTTP/1.1")
    assert writes == expected
