"""Attempt archives use one governed redirect and bounded foreign streaming."""

from __future__ import annotations

import io
import logging
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from auto_coder.util import gh_cache
from auto_coder.util.github_request_outcome import GitHubRequestRefused, github_http_client

PATH = "/repos/owner/repo/actions/runs/10/attempts/1/logs"
SIGNED = "https://productionresultssa12.blob.core.windows.net/actions-results/logs.zip?sig=private-capability"
RECEIVER = "https://results-receiver.actions.githubusercontent.com/actions-results/logs.zip?sig=private-capability"


class ArchiveStream(httpx.SyncByteStream):
    def __init__(self, chunks, *, fail=False, on_read=lambda: None):
        self.chunks = chunks
        self.fail = fail
        self.on_read = on_read
        self.reads = 0
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            self.reads += 1
            self.on_read()
            yield chunk
        if self.fail:
            raise httpx.ReadError("private-capability secret foreign body")

    def close(self):
        self.closed = True


def _transport(monkeypatch, stream, *, location=SIGNED, native_status=302, foreign_status=200, headers=None, clock=None, path=PATH, storage_error=None):
    sent, admitted, observed = [], [], []
    eager = MagicMock()
    monkeypatch.setattr(gh_cache, "get_caching_client", lambda *args, **kwargs: eager)

    def handler(request):
        sent.append(request)
        if request.url.host == "api.github.com":
            assert request.url.path == path
            native_headers = {"set-cookie": "native-session=native-cookie; Secure; Path=/"}
            if location is not None:
                native_headers["location"] = location
            return httpx.Response(native_status, headers=native_headers, request=request)
        assert str(request.url) == location
        if storage_error is not None:
            raise storage_error
        return httpx.Response(foreign_status, stream=stream, headers=headers or {}, request=request)

    wire = httpx.MockTransport(handler)

    def client(**kwargs):
        return github_http_client(**kwargs, transport=wire)

    monkeypatch.setattr(gh_cache, "github_http_client", client)
    if clock is not None:
        monkeypatch.setattr(gh_cache.time, "monotonic", lambda: clock[0])
    api = gh_cache.get_ghapi_client("native-controller-secret", admission_hook=lambda context: admitted.append(context), observation_hook=observed.append, subsystem="adversarial-ci-evidence")
    return api, sent, admitted, observed, eager


def test_actions_artifact_transport_uses_native_id_and_never_forwards_credentials(monkeypatch):
    stream = ArchiveStream([b"PK\x03\x04", b"archive"])
    _, sent, _, _, _ = _transport(monkeypatch, stream, path="/repos/owner/repo/actions/artifacts/391/zip")
    client = gh_cache.GitHubGitDataClient("native-secret", "owner/repo")
    assert client.download_actions_artifact(391, max_bytes=11) == b"PK\x03\x04archive"
    assert len(sent) == 2 and sent[0].headers["authorization"] == "Bearer native-secret"
    assert "authorization" not in sent[1].headers and "cookie" not in sent[1].headers and stream.closed
    with pytest.raises(ValueError, match="artifact ID"):
        client.download_actions_artifact(False, max_bytes=11)
    assert len(sent) == 2


def _assert_one_governed_send(sent, admitted, observed, eager, *, foreign=True):
    assert len(sent) == (2 if foreign else 1)
    assert len(admitted) == len(observed) == 1
    assert (admitted[0].method, admitted[0].kind, admitted[0].repository) == ("GET", "read", "owner/repo")
    assert admitted[0].endpoint_template.endswith("/logs")
    assert observed[0].status == 302
    assert sent[0].headers["authorization"] == "token native-controller-secret"
    if foreign:
        assert "authorization" not in sent[1].headers
        assert "cookie" not in sent[1].headers
        assert sent[1].headers["accept-encoding"] == "identity"
    eager.request.assert_not_called()


@pytest.mark.parametrize("location,headers", [(SIGNED, {"content-length": "11"}), (RECEIVER, {})])
def test_attempt_stream_preserves_native_governor_and_hides_signed_diagnostics(monkeypatch, caplog, location, headers):
    caplog.set_level(logging.INFO, logger="httpx")
    stream = ArchiveStream([b"PK\x03\x04", b"payload"])
    api, sent, admitted, observed, eager = _transport(monkeypatch, stream, location=location, headers=headers)
    assert api(PATH, verb="GET", max_response_bytes=11) == b"PK\x03\x04payload"
    assert stream.reads == 2 and stream.closed
    _assert_one_governed_send(sent, admitted, observed, eager)
    assert "private-capability" not in caplog.text and "blob.core.windows.net" not in caplog.text
    assert "native-controller-secret" not in caplog.text
    assert "results-receiver.actions.githubusercontent.com" not in caplog.text


@pytest.mark.parametrize("case", ["length", "bad-length", "negative-length", "short", "extra", "actual", "elapsed", "read-error", "encoded", "redirect", "forbidden", "malformed"])
@pytest.mark.parametrize("location", [SIGNED, RECEIVER])
def test_foreign_archive_rejection_stops_before_unbounded_buffering(monkeypatch, caplog, case, location):
    caplog.set_level(logging.INFO, logger="httpx")
    clock = [0.0]
    stream = ArchiveStream([b"PK\x03\x04" + b"a" * 5] * 1000, fail=case == "read-error", on_read=(lambda: clock.__setitem__(0, 61.0)) if case == "elapsed" else lambda: None)
    headers = {}
    if case in {"length", "bad-length", "negative-length", "short", "extra"}:
        headers["content-length"] = {"length": "99999999999999999999", "bad-length": "9, 9", "negative-length": "-1", "short": "10", "extra": "1"}[case]
    if case in {"short", "extra", "read-error"}:
        stream.chunks = [b"PK\x03\x04x"]
    if case == "malformed":
        stream.chunks = [b"not ZIP!!"] * 1000
    if case == "encoded":
        headers["content-encoding"] = "gzip"
    api, sent, admitted, observed, eager = _transport(monkeypatch, stream, location=location, headers=headers, foreign_status=302 if case == "redirect" else 403 if case == "forbidden" else 200, clock=clock)
    with pytest.raises(ValueError, match="Attempt archive transfer unavailable or rejected") as failure:
        api(PATH, verb="GET", max_response_bytes=10, max_download_seconds=60)
    assert stream.closed
    if case in {"length", "bad-length", "negative-length", "encoded", "redirect", "forbidden"}:
        assert stream.reads == 0
    elif case == "actual":
        assert stream.reads == 2
    elif case == "elapsed":
        assert stream.reads <= 2
    else:
        assert stream.reads == 1
    _assert_one_governed_send(sent, admitted, observed, eager)
    assert isinstance(failure.value, gh_cache.AttemptArchiveBudgetExceeded) is (case in {"actual", "elapsed", "length"})
    assert failure.value.__cause__ is None
    assert "private-capability" not in str(failure.value) + caplog.text
    assert "secret foreign body" not in str(failure.value) + caplog.text


@pytest.mark.parametrize(
    "location",
    [
        None,
        "",
        "/relative",
        "http://productionresultssa12.blob.core.windows.net/logs",
        "https://attacker.example/logs",
        "https://productionresultssa12.blob.core.windows.net.attacker.example/logs",
        "https://user@productionresultssa12.blob.core.windows.net/logs",
        "https://productionresultssa12.blob.core.windows.net:444/logs",
        "https://results-receiver.actions.githubusercontent.com.attacker.example/logs",
        "https://attacker.results-receiver.actions.githubusercontent.com/logs",
        "https://fake-results-receiver.actions.githubusercontent.com/logs",
        "https://results-receiver.actions.githubusercontent.com./logs",
        "http://results-receiver.actions.githubusercontent.com/logs",
        "https://user@results-receiver.actions.githubusercontent.com/logs",
        "https://results-receiver.actions.githubusercontent.com:444/logs",
        SIGNED + "#fragment",
        "https://127.0.0.1/logs",
        "https://api.github.com/repos/owner/repo/actions/runs/11/logs",
        SIGNED + "\n",
    ],
)
def test_unsafe_native_location_never_sends_a_download(monkeypatch, location):
    stream = ArchiveStream([b"never read"])
    api, sent, admitted, observed, eager = _transport(monkeypatch, stream, location=location)
    with pytest.raises(ValueError):
        api(PATH, verb="GET", max_response_bytes=10)
    assert stream.reads == 0
    _assert_one_governed_send(sent, admitted, observed, eager, foreign=False)


@pytest.mark.parametrize("status", [200, 301, 303, 307, 403, 404])
def test_unexpected_native_status_never_follows(monkeypatch, status):
    stream = ArchiveStream([b"never read"])
    api, sent, admitted, observed, eager = _transport(monkeypatch, stream, native_status=status)
    with pytest.raises(ValueError):
        api(PATH, verb="GET", max_response_bytes=10)
    assert len(sent) == len(admitted) == len(observed) == 1
    assert observed[0].status == status
    assert stream.reads == 0
    eager.request.assert_not_called()


def test_governor_refusal_does_not_send_or_retry(monkeypatch):
    stream = ArchiveStream([b"never read"])
    _, sent, _, _, _ = _transport(monkeypatch, stream)
    observed = []
    api = gh_cache.get_ghapi_client("native-controller-secret", admission_hook=lambda _: False, observation_hook=observed.append)
    with pytest.raises(GitHubRequestRefused):
        api(PATH, verb="GET", max_response_bytes=10)
    assert sent == [] and stream.reads == 0
    assert len(observed) == 1


def test_actions_read_credential_is_selected_once_and_never_forwarded(monkeypatch):
    from auto_coder.github_controller_auth import ControllerCredential

    stream = ArchiveStream([b"PK\x03\x04payload"])
    _, sent, _, _, eager = _transport(monkeypatch, stream)
    controller = object.__new__(gh_cache.GitHubClient)
    controller.token = "initial-secret"
    credential = MagicMock(return_value=ControllerCredential("rotated-secret", "app", repository="owner/repo"))
    monkeypatch.setattr(controller, "_credential_for", credential)
    admitted, observed = [], []
    api = controller.api_for("owner/repo", required_permissions={"actions": "read"}, subsystem="adversarial-ci-evidence", admission_hook=lambda context: admitted.append(context), observation_hook=observed.append)
    assert api(PATH, verb="GET", max_response_bytes=11) == b"PK\x03\x04payload"
    credential.assert_called_once_with("owner/repo", {"actions": "read"})
    assert len(sent) == 2 and len(admitted) == len(observed) == 1
    assert sent[0].headers["authorization"] == "Bearer rotated-secret"
    assert "authorization" not in sent[1].headers and "cookie" not in sent[1].headers
    eager.request.assert_not_called()


def test_normal_cached_routes_keep_their_dispatch(monkeypatch):
    stream = ArchiveStream([b"never read"])
    api, sent, _, _, eager = _transport(monkeypatch, stream)
    eager.request.return_value = httpx.Response(200, json={"id": 10}, request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/actions/runs/10"))
    assert api("/repos/owner/repo/actions/runs/10", verb="GET") == {"id": 10}
    eager.request.assert_called_once()
    assert sent == []


def test_ordinary_entry_uses_bounded_attempt_transport_for_searchable_evidence(monkeypatch, tmp_path):
    from tests.test_ci_review_evidence import NativeCI, _payload, _review

    buf = io.BytesIO()
    text = "start\n" + "routine output\n" * 1000 + "OFF_EXCERPT_PROOF\n" + "routine output\n" * 1000 + "end\n"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("0_Environment verification.txt", text)
    stream = ArchiveStream([buf.getvalue()])
    api, sent, admitted, observed, eager = _transport(monkeypatch, stream)
    original = NativeCI.__call__

    def dispatch(self, path, **kwargs):
        return api(path, **kwargs) if path.endswith("/logs") else original(self, path, **kwargs)

    monkeypatch.setattr(NativeCI, "__call__", dispatch)
    seen = []

    def inspect(prompt, correction):
        job = _payload(prompt)["job_execution_evidence"]["runs"][0]["jobs"][0]
        assert job["log_source"] == "complete"
        assert "OFF_EXCERPT_PROOF" not in job["log"]
        path = Path(job["search"]["path"])
        assert path.read_text() == text and path.stat().st_mode & 0o777 == 0o400
        seen.append(path)

    result, _, _ = _review(NativeCI(), tmp_path, inspect=inspect)
    assert result.result == "INCONCLUSIVE"
    assert len(seen) == 1 and not seen[0].exists()
    assert stream.closed
    _assert_one_governed_send(sent, admitted, observed, eager)


@pytest.mark.parametrize("cancelled", [False, True])
def test_ordinary_archive_refusal_has_no_wire_or_per_job_fallback(monkeypatch, tmp_path, cancelled):
    from auto_coder.util.github_request_outcome import GitHubReadCancelled
    from tests.test_ci_review_evidence import NativeCI, _payload, _review

    stream = ArchiveStream([b"never read"])
    _, sent, _, _, eager = _transport(monkeypatch, stream)
    admissions, observed = [], []

    def refuse(context):
        admissions.append(context)
        if cancelled:
            raise GitHubReadCancelled()
        return False

    api = gh_cache.get_ghapi_client("synthetic", admission_hook=refuse, observation_hook=observed.append)
    original = NativeCI.__call__

    def dispatch(self, path, **kwargs):
        return api(path, **kwargs) if path.endswith("/logs") else original(self, path, **kwargs)

    monkeypatch.setattr(NativeCI, "__call__", dispatch)
    result, prompt, _ = _review(NativeCI(), tmp_path)
    packet = _payload(prompt)["job_execution_evidence"]
    assert packet["disposition"] == "partial" and not result.is_pass
    job = packet["runs"][0]["jobs"][0]
    assert job["log_source"] == "unavailable" and job["search"] is None
    assert job["diagnostic"] == "Attempt archive unavailable: " + ("GitHubReadCancelled" if cancelled else "GitHubRequestRefused")
    assert len(admissions) == 1 and len(observed) == (0 if cancelled else 1)
    assert sent == [] and stream.reads == 0
    eager.request.assert_not_called()


@pytest.mark.parametrize("case", ["text", "too_large", "foreign"])
def test_budgeted_job_log_uses_credential_free_storage(monkeypatch, case):
    path = "/repos/owner/repo/actions/jobs/11/logs"
    stream = ArchiveStream([b"Error: ", b"timeout"])
    api, sent, admitted, observed, eager = _transport(monkeypatch, stream, path=path, location="https://attacker.example/log" if case == "foreign" else SIGNED)
    if case == "text":
        assert api(path, verb="GET", max_response_bytes=14) == b"Error: timeout"
    else:
        with pytest.raises(gh_cache.AttemptArchiveBudgetExceeded if case == "too_large" else ValueError):
            api(path, verb="GET", max_response_bytes=13)
    _assert_one_governed_send(sent, admitted, observed, eager, foreign=case != "foreign")
    assert stream.reads == (0 if case == "foreign" else 2)


@pytest.mark.parametrize("error,reason", [(httpx.ConnectError, gh_cache.JobLogFailure.CONNECTION), (httpx.ReadTimeout, gh_cache.JobLogFailure.TIMEOUT)])
def test_job_log_storage_failure_is_distinct_from_transfer_budget(monkeypatch, caplog, error, reason):
    caplog.set_level(logging.DEBUG, logger="httpx")
    path = "/repos/owner/repo/actions/jobs/11/logs"
    stream = ArchiveStream([])
    api, sent, admitted, observed, eager = _transport(monkeypatch, stream, path=path, storage_error=error(f"storage request failed: {SIGNED}"))
    with pytest.raises(gh_cache.JobLogTransferUnavailable) as failed:
        gh_cache.official_job_log(api, "owner/repo", 11, max_download_seconds=20.0)
    assert failed.value.reason is reason and str(failed.value) == reason.value
    assert failed.value.__cause__ is None and failed.value.__suppress_context__
    assert stream.reads == 0 and "private-capability" not in caplog.text
    _assert_one_governed_send(sent, admitted, observed, eager)


def test_empty_job_log_is_a_successful_empty_transfer(monkeypatch):
    stream = ArchiveStream([])
    api, sent, admitted, observed, eager = _transport(monkeypatch, stream, path="/repos/owner/repo/actions/jobs/11/logs", headers={"content-length": "0"})
    assert gh_cache.official_job_log(api, "owner/repo", 11, max_download_seconds=20.0) == ""
    assert stream.closed
    _assert_one_governed_send(sent, admitted, observed, eager)
