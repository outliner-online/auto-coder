"""Access telemetry follows actual sends independently of cache and admission."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
import pytest

from auto_coder.github_api_log import setup_github_api_logging, shutdown_github_api_logging
from auto_coder.github_quota_identity import GitHubQuotaIdentity, register_quota_identity
from auto_coder.util.gh_cache import GitHubClient, get_caching_client, get_ghapi_client
from auto_coder.util.github_request_outcome import (
    DiagnosticTransport,
    GitHubRequestError,
    GitHubRequestRefused,
    begin_operation,
    github_http_client,
    guard_github_mutations,
    take_wire_outcomes,
)


@pytest.fixture
def access_records(monkeypatch):
    records = []
    monkeypatch.setattr("auto_coder.util.github_request_outcome.emit_github_api_event", records.append)
    begin_operation()
    yield records
    take_wire_outcomes()


def _bind(token, installation=12, role="controller", origin="https://api.github.com"):
    register_quota_identity(token, GitHubQuotaIdentity(quota_key=f"app_installation:99:{installation}", credential_role=role, auth_kind="app_installation", app_id=99, installation_id=installation, attribution="known"), origin)


def _events(records, name):
    return [row for row in records if row["event"] == name]


def test_real_hishel_revalidation_retains_raw_304_and_excludes_cache_quota(tmp_path, monkeypatch, access_records):
    monkeypatch.chdir(tmp_path)
    _bind("cache-token-canary")
    sent = []

    def respond(_transport, request):
        sent.append(request.headers.get("If-None-Match"))
        if len(sent) == 1:
            return httpx.Response(200, headers={"Cache-Control": "private, max-age=0", "ETag": '"rev1"', "X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "4567"}, json={"number": 10})
        return httpx.Response(304, headers={"Cache-Control": "private, max-age=3600", "ETag": '"rev1"', "X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "4567"})

    with patch.object(httpx.HTTPTransport, "handle_request", respond), get_caching_client(admission_hook=lambda _: True) as cached:
        with patch("auto_coder.util.gh_cache.get_caching_client", return_value=cached), patch("auto_coder.util.gh_cache.boundary_hooks", return_value=(None, None)):
            github = GitHubClient("cache-token-canary")
            for _ in range(3):
                assert github.get_issue_dispatch_snapshot_strict("o/r", 10) == {"number": 10}
    assert sent == [None, '"rev1"']
    responses = _events(access_records, "wire_response")
    assert [row["status"] for row in responses] == [200, 304]
    assert [row["rate_limit_remaining"] for row in responses] == [4567, 4567]
    assert {row["quota_key"] for row in responses} == {"app_installation:99:12"}
    assert len({row["attempt_id"] for row in responses}) == 2
    assert len(_events(access_records, "wire_start")) == 2
    hits = _events(access_records, "local_cache_hit")
    assert len(hits) == 1
    assert hits[0]["rate_limit_remaining"] is None
    assert "cache-token-canary" not in json.dumps(access_records)


def test_redirect_hops_are_counted_but_signed_artifact_download_is_excluded(access_records):
    _bind("redirect-token")
    sent = []

    def respond(request):
        sent.append(request)
        if request.url.path == "/repos/o/r/actions/artifacts/5/zip":
            return httpx.Response(302, headers={"Location": "/repos/o/r/actions/artifacts/6/zip", "X-RateLimit-Remaining": "42"})
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"Location": "https://objects.example.test/bytes?signature=SIGNED-CANARY", "X-RateLimit-Remaining": "41"})
        return httpx.Response(200, content=b"artifact-bytes", headers={"X-RateLimit-Remaining": "999"})

    with github_http_client(subsystem="artifact", transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        response = client.get("https://api.github.com/repos/o/r/actions/artifacts/5/zip", headers={"Authorization": "Bearer redirect-token"})
    assert response.content == b"artifact-bytes"
    assert len(sent) == 3
    assert "authorization" not in sent[-1].headers
    responses = _events(access_records, "wire_response")
    assert [row["status"] for row in responses] == [302, 302]
    assert [row["rate_limit_remaining"] for row in responses] == [42, 41]
    assert len(_events(access_records, "wire_start")) == 2
    assert "SIGNED-CANARY" not in json.dumps(access_records)
    assert "objects.example.test" not in json.dumps(access_records)


def test_admission_refusal_never_logs_a_wire_attempt(access_records):
    sent = []
    with github_http_client(subsystem="refused", admission_hook=lambda _: False, transport=httpx.MockTransport(lambda request: sent.append(request))) as client:
        with pytest.raises(GitHubRequestRefused):
            client.get("https://api.github.com/repos/o/r/issues/1")
    assert sent == []
    assert _events(access_records, "wire_start") == []
    assert _events(access_records, "wire_response") == []


def test_actual_credential_is_resolved_after_authority_guard_rebinding(access_records):
    _bind("old-token", installation=12)
    _bind("current-token", installation=34, role="reviewer")
    sent = []

    def rebind(request, context):
        request.headers["Authorization"] = "Bearer current-token"

    def respond(request):
        sent.append(request.headers["Authorization"])
        return httpx.Response(201, json={"id": 1})

    with github_http_client(subsystem="rebound", transport=httpx.MockTransport(respond)) as client:
        with guard_github_mutations(lambda request, context: None, rebind):
            client.post("https://api.github.com/repos/o/r/issues/1/comments", headers={"Authorization": "Bearer old-token"}, json={"body": "BODY-CANARY"})
    assert sent == ["Bearer current-token"]
    row = _events(access_records, "wire_response")[0]
    assert row["quota_key"] == "app_installation:99:34"
    assert row["credential_role"] == "reviewer"
    assert "BODY-CANARY" not in json.dumps(access_records)


def test_graphql_http_200_throttle_enriches_one_raw_wire_receipt(access_records):
    def respond(request):
        return httpx.Response(200, json={"data": {}, "errors": [{"type": "RATE_LIMITED", "message": "secret-error"}]}, headers={"X-RateLimit-Resource": "graphql"}, request=request)

    with httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(respond))) as cached:
        with patch("auto_coder.util.gh_cache.get_caching_client", return_value=cached):
            with pytest.raises(GitHubRequestError):
                get_ghapi_client("graphql-token")("/graphql", verb="POST", data={"query": 'mutation CloseThread { closeThread(input: {text: "QUERY-CANARY"}) { id } }'})
    responses = _events(access_records, "wire_response")
    details = _events(access_records, "wire_detail")
    assert len(responses) == len(details) == 1
    assert responses[0]["status"] == 200
    assert details[0]["attempt_id"] == responses[0]["attempt_id"]
    assert details[0]["classification"] == "throttled"
    assert responses[0]["graphql_operation"] == "CloseThread"
    assert "QUERY-CANARY" not in json.dumps(access_records)
    assert "secret-error" not in json.dumps(access_records)


def test_known_user_is_learned_from_existing_identity_response_without_extra_requests(access_records):
    sent = []

    def respond(request):
        sent.append(request.url.path)
        return httpx.Response(200, json={"id": 1234, "login": "user"})

    with github_http_client(subsystem="identity", transport=httpx.MockTransport(respond)) as client:
        client.get("https://api.github.com/user", headers={"Authorization": "Bearer user-token-canary"})
        client.get("https://api.github.com/repos/o/r/issues", headers={"Authorization": "Bearer user-token-canary"})
    assert sent == ["/user", "/repos/o/r/issues"]
    assert _events(access_records, "wire_detail")[0]["quota_key"] == "user:1234"
    assert _events(access_records, "wire_response")[1]["quota_key"] == "user:1234"


def test_body_failure_retains_one_received_response_and_no_replay(access_records):
    class BrokenBody(httpx.SyncByteStream):
        def __iter__(self):
            raise httpx.ReadError("BODY-FAILURE-CANARY")

    sends = []

    def respond(request):
        sends.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "20", "X-RateLimit-Remaining": "0"}, stream=BrokenBody())

    with github_http_client(subsystem="broken-body", transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(httpx.ReadError):
            client.get("https://api.github.com/repos/o/r/issues")
    assert sends == ["/repos/o/r/issues"]
    responses = _events(access_records, "wire_response")
    assert len(responses) == 1
    assert responses[0]["status"] == 429
    assert responses[0]["classification"] == "primary_throttled"
    assert responses[0]["retry_after_seconds"] == 20
    assert _events(access_records, "wire_failure") == []
    assert "BODY-FAILURE-CANARY" not in json.dumps(access_records)


def test_logging_failure_never_changes_response_or_governor_observation(monkeypatch):
    def fail_log(payload):
        raise OSError("full disk")

    monkeypatch.setattr("auto_coder.util.github_request_outcome.emit_github_api_event", fail_log)
    observations = []
    with github_http_client(subsystem="sink-failure", observation_hook=observations.append, transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))) as client:
        assert client.get("https://api.github.com/repos/o/r/issues").json() == {"ok": True}
    assert len(observations) == 1
    assert observations[0].status == 200


def test_real_http_round_trip_reaches_dedicated_file_and_stdout(tmp_path, capsys):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-RateLimit-Resource", "core")
            self.send_header("X-RateLimit-Limit", "5000")
            self.send_header("X-RateLimit-Remaining", "4998")
            self.send_header("X-GitHub-Request-Id", "local-wire-1")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    _bind("local-http-token-canary", origin=origin)
    setup_github_api_logging(tmp_path, enabled=True)
    try:
        with github_http_client(subsystem="local-http-smoke", api_origin=origin) as client:
            assert client.get(f"{origin}/repos/o/r/issues/2?secret=QUERY-STRING-CANARY", headers={"Authorization": "Bearer local-http-token-canary"}).json() == {"ok": True}
    finally:
        shutdown_github_api_logging()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    text = files[0].read_text()
    rows = [json.loads(line) for line in text.splitlines()]
    response = _events(rows, "wire_response")
    assert len(response) == 1
    assert response[0]["quota_key"] == "app_installation:99:12"
    assert response[0]["github_request_id"] == "local-wire-1"
    assert response[0]["rate_limit_remaining"] == 4998
    output = capsys.readouterr().out
    assert '"wire_response"' in output
    assert "local-http-token-canary" not in text + output
    assert "QUERY-STRING-CANARY" not in text + output
