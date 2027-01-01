import functools
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import types
import uuid
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, cast
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import httpx
from ghapi.all import GhApi
from github import GithubException
from hishel import CacheOptions
from hishel import Request as CacheRequest
from hishel import Response as CacheResponse
from hishel import SpecificationPolicy, SyncSqliteStorage
from hishel.httpx import SyncCacheClient, SyncCacheTransport

from ..adopted_specification_section import issue_author_text
from ..logger_config import get_logger
from .github_request_outcome import (
    AdmissionHook,
    DeliveryCertainty,
    DiagnosticTransport,
    GitHubApiOutcome,
    GitHubMutationAuthorityRetry,
    GitHubReadCancelled,
    GitHubRequestContext,
    GitHubRequestError,
    GitHubRequestOutcome,
    GitHubResponseMetadata,
    ObservationHook,
    RequestProvenance,
    begin_operation,
    boundary_hooks,
    finalize_response,
    github_http_client,
    guard_github_mutations,
    instrument_github_client,
    log_outcome,
    paginated_github_reads,
    response_metadata,
    take_wire_outcomes,
)

if TYPE_CHECKING:
    from ..controller_identity_history import ControllerAuthorSet, ControllerHistoryCache
    from ..github_app_reviewer import ReviewerAppIdentity
    from ..github_controller_auth import ControllerAuthProvider, ControllerCredential, ControllerIdentity
    from ..issue_review_publication import PublicationReceipt

logger = get_logger(__name__)
IMPLEMENTATION_READY_LABEL = "implementation-ready"
_ORIGINAL_HTTPX_GET = httpx.get
_ATTEMPT_LOG_PATH = re.compile(r"/repos/[^/?#]+/[^/?#]+/actions/runs/[1-9][0-9]*/attempts/[1-9][0-9]*/logs")
_JOB_LOG_PATH = re.compile(r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/jobs/[1-9][0-9]*/logs")
_ARTIFACT_ZIP_PATH = re.compile(r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/artifacts/[1-9][0-9]*/zip")


class AttemptArchiveBudgetExceeded(ValueError):
    """The exact-attempt stream exceeded its byte or elapsed limit."""


MAX_JOB_LOG_BYTES = 4 * 1024 * 1024


class JobLogFailure(Enum):
    NATIVE = "native job log request failed"
    REDIRECT = "job log redirect rejected"
    CONNECTION = "job log storage connection failed"
    TIMEOUT = "job log storage transport timed out"
    STORAGE = "job log storage response unavailable or invalid"


class JobLogTransferUnavailable(ValueError):
    def __init__(self, reason: JobLogFailure):
        super().__init__(reason.value)
        self.reason = reason


class InvalidJobLog(ValueError):
    """The official response is neither valid UTF-8 nor usable log text."""


def official_job_log(api: Callable, repository: str, job_id: int, *, max_download_seconds: float | None = None) -> str:
    """Read an official job log, optionally via the bounded storage transport."""
    options = {} if max_download_seconds is None else {"max_response_bytes": MAX_JOB_LOG_BYTES, "max_download_seconds": max_download_seconds}
    raw = api(f"/repos/{repository}/actions/jobs/{job_id}/logs", verb="GET", **options)
    if not isinstance(raw, (str, bytes)):
        raise InvalidJobLog("Official job log unavailable")
    try:
        payload = raw.encode() if isinstance(raw, str) else raw
        if len(payload) > MAX_JOB_LOG_BYTES:
            raise AttemptArchiveBudgetExceeded("Official job log exceeds its byte limit")
        return payload.decode("utf-8", errors="strict")
    except UnicodeError:
        raise InvalidJobLog("Official job log is not UTF-8") from None


@contextmanager
def _attempt_download_diagnostics() -> Iterator[None]:
    """Redact this transfer's third-party HTTP logs, without changing levels."""
    owner_thread = threading.get_ident()

    class TransferFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            if threading.get_ident() == owner_thread:
                record.msg = "Attempt archive HTTP transfer (details withheld)"
                record.args = ()
                record.exc_info = None
                record.stack_info = None
            return True

    names = {"httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks"}
    names.update(name for name in logging.Logger.manager.loggerDict if name.startswith("httpcore."))
    sinks = [logging.getLogger(name) for name in names]
    redactor = TransferFilter()
    for sink in sinks:
        sink.addFilter(redactor)
    try:
        yield
    finally:
        for sink in sinks:
            sink.removeFilter(redactor)


def _download_attempt_archive(url: str, headers: Mapping[str, str], *, max_bytes: int, max_seconds: float, admission_hook: AdmissionHook | None, observation_hook: ObservationHook | None, subsystem: str, artifact: bool = False, job_log: bool = False) -> bytes:
    """One governed API redirect and one credential-free bounded storage read."""
    if type(max_bytes) is not int or max_bytes <= 0 or not 0 < max_seconds <= 300:
        raise ValueError("Invalid attempt archive transfer budget")
    origin = httpx.URL(url)
    path = _JOB_LOG_PATH if job_log else _ARTIFACT_ZIP_PATH if artifact else _ATTEMPT_LOG_PATH
    if origin.scheme != "https" or origin.host != "api.github.com" or origin.port not in (None, 443) or origin.userinfo or origin.query or origin.fragment or not path.fullmatch(origin.path):
        raise ValueError("Invalid native attempt archive endpoint")
    deadline = time.monotonic() + max_seconds

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise AttemptArchiveBudgetExceeded("Attempt archive transfer unavailable or rejected: elapsed limit")
        return min(30.0, seconds)

    # Match CachedGhApi's operation boundary. The native response hook consumes
    # this operation's receipt before any foreign response can reach that hook.
    begin_operation()
    failure = JobLogFailure.NATIVE
    try:
        with github_http_client(subsystem=subsystem, follow_redirects=False, timeout=remaining(), admission_hook=admission_hook, observation_hook=observation_hook) as native:
            response = native.get(url, headers={key.lower(): value for key, value in headers.items()}, follow_redirects=False)
            try:
                remaining()
                if response.status_code != 302:
                    raise ValueError("Native attempt archive did not supply the expected redirect")
                failure = JobLogFailure.REDIRECT
                location = response.headers.get("location", "")
                if not location or any(ord(char) <= 32 or ord(char) == 127 for char in location):
                    raise ValueError("Invalid attempt archive redirect")
                target = httpx.URL(location)
                # Only the native Actions results storage hosts are admitted.
                # No API/repository moves, userinfo, alternate ports or further
                # redirects can turn this download into another authority read.
                allowed_host = target.host == "results-receiver.actions.githubusercontent.com" or re.fullmatch(r"productionresultssa[0-9]+\.blob\.core\.windows\.net", target.host) is not None
                if target.scheme != "https" or target.port not in (None, 443) or target.userinfo or target.fragment or not allowed_host:
                    raise ValueError("Unexpected attempt archive storage origin")
            finally:
                response.close()
        # A fresh client has no native headers, auth, cookies or redirect state.
        # DiagnosticTransport excludes this foreign origin from GitHub receipts;
        # its response hook consequently leaves the body available for streaming.
        failure = JobLogFailure.STORAGE
        with github_http_client(subsystem=subsystem, follow_redirects=False, timeout=remaining(), admission_hook=admission_hook, observation_hook=observation_hook) as storage:
            with storage.stream("GET", target, headers={"Accept-Encoding": "identity"}, follow_redirects=False, timeout=remaining()) as archive:
                remaining()
                if archive.status_code != 200 or archive.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("Unavailable or encoded attempt archive")
                length = archive.headers.get("content-length")
                if length is not None and (not re.fullmatch(r"[0-9]+", length) or len(length) > 20):
                    raise ValueError("Invalid attempt archive length")
                if length is not None and int(length) > max_bytes:
                    raise AttemptArchiveBudgetExceeded("Attempt archive transfer unavailable or rejected: declared byte limit")
                accepted_bytes = min(max_bytes, int(length)) if length is not None else max_bytes
                if not job_log and accepted_bytes == 0:
                    raise ValueError("Empty attempt archive")
                result = bytearray()
                chunks = iter(archive.iter_raw())
                while True:
                    remaining()
                    try:
                        chunk = next(chunks)
                    except StopIteration:
                        break
                    # Do not coalesce many tiny wire chunks before checking the
                    # deadline: a trickling response must not defer this check.
                    # Check after every bounded read, before retaining any bytes.
                    remaining()
                    if len(chunk) > max_bytes - len(result):
                        raise AttemptArchiveBudgetExceeded("Attempt archive transfer unavailable or rejected: actual byte limit")
                    if len(chunk) > accepted_bytes - len(result):
                        raise ValueError("Attempt archive exceeds transfer byte budget")
                    if not job_log and len(result) < 4:
                        prefix = bytes(result) + chunk[: 4 - len(result)]
                        if len(prefix) == 4 and prefix != b"PK\x03\x04":
                            raise ValueError("Malformed attempt archive header")
                    result.extend(chunk)
                remaining()
                if (not job_log and len(result) < 4) or (length is not None and len(result) != int(length)):
                    raise ValueError("Empty or incomplete attempt archive")
                return bytes(result)
    except (AttemptArchiveBudgetExceeded, GitHubReadCancelled, GitHubRequestError):
        # Retain native governor refusal/throttling semantics and typed receipts.
        raise
    except Exception as exc:
        # Foreign exceptions may embed signed capabilities. Never expose their
        # text, request, response, or exception chain to diagnostics/history.
        if job_log:
            if failure is JobLogFailure.STORAGE and isinstance(exc, httpx.ConnectError):
                failure = JobLogFailure.CONNECTION
            elif failure is JobLogFailure.STORAGE and isinstance(exc, httpx.TimeoutException):
                failure = JobLogFailure.TIMEOUT
            raise JobLogTransferUnavailable(failure) from None
        raise ValueError("Attempt archive transfer unavailable or rejected") from None


def _strict_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
    """Send one cache-bypassing controller request through the shared boundary."""
    # Existing callers' controlled test transports historically replace the
    # module-level convenience function. Production always retains the original
    # function and therefore always takes the instrumented route below.
    if method == "GET" and httpx.get is not _ORIGINAL_HTTPX_GET:
        return httpx.get(url, **kwargs)
    kwargs.pop("follow_redirects", None)
    timeout = kwargs.pop("timeout", 30.0)
    with github_http_client(subsystem="controller-strict", timeout=timeout) as client:
        return client.request(method, url, follow_redirects=False, **kwargs)


@dataclass(frozen=True)
class GitDataResponse:
    """Status and decoded body from an uncached Git-data request."""

    status: int
    data: object = None


@dataclass(frozen=True)
class _ControllerCredentialSnapshot:
    """A token-specific proof adapter that never reselects the caller's token."""

    client: "GitHubClient" = field(repr=False)
    token: str = field(repr=False)
    _controller_history_cache: "ControllerHistoryCache" = field(repr=False)
    proven_identity: Optional["ControllerIdentity"] = None
    local_only: bool = False
    api_origin: str = "https://api.github.com"

    def get_authenticated_controller_identity(self, repo_name: str | None = None) -> "ControllerIdentity":
        if self.proven_identity is not None:
            return self.proven_identity
        if self.local_only:
            raise RuntimeError("Controller identity proof is unavailable at dispatch")
        return self.client._controller_identity_for_token(self.token, repo_name)

    def resolve_github_account_identity(self, login: str) -> "ControllerIdentity":
        if self.local_only:
            raise RuntimeError("Controller history changed at dispatch")
        return self.client._account_identity_for_token(self.token, login)


class GitHubGitDataClient:
    """Small uncached REST boundary for exact Git tag/ref operations."""

    def __init__(self, token: str, repository: str, api_url: str = "https://api.github.com", timeout: float = 30.0) -> None:
        self._repository = repository
        self._api_url = api_url.rstrip("/")
        self._base = f"{self._api_url}/repos/{repository}"
        self._timeout = timeout
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if not token:
            # Original source evidence for public repositories can be read
            # without provisioning a credential to a replaceable manager.
            self._headers.pop("Authorization")

    def download_actions_artifact(self, artifact_id: int, *, max_bytes: int) -> bytes:
        """Fetch an immutable Actions ZIP using the bounded credential-free storage transport."""
        if type(artifact_id) is not int or artifact_id <= 0:
            raise ValueError("Invalid Actions artifact ID")
        with _attempt_download_diagnostics():
            return _download_attempt_archive(f"{self._base}/actions/artifacts/{artifact_id}/zip", self._headers, max_bytes=max_bytes, max_seconds=self._timeout, admission_hook=None, observation_hook=None, subsystem="git-data", artifact=True)

    def same_repository(self, historical_repository: str) -> bool:
        """Prove a retained name identifies this repository without following redirects."""
        if any(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name) is None for name in (self._repository, historical_repository)):
            raise RuntimeError("repository identity name is invalid")

        def canonical_id(response: httpx.Response, name: str) -> int:
            try:
                data = response.json()
            except ValueError as exc:
                raise RuntimeError("repository identity metadata is malformed") from exc
            if response.status_code != 200 or not isinstance(data, dict):
                raise RuntimeError("repository identity metadata is unavailable")
            numeric_id, full_name = data.get("id"), data.get("full_name")
            if type(numeric_id) is not int or numeric_id <= 0 or not isinstance(full_name, str) or full_name.casefold() != name.casefold():
                raise RuntimeError("repository identity metadata conflicts")
            return numeric_id

        try:
            with github_http_client(subsystem="git-data", api_origin=self._api_url, timeout=self._timeout, follow_redirects=False) as client:
                current = client.get(self._base, headers=self._headers)
                numeric_id = canonical_id(current, self._repository)
                historical = client.get(f"{self._api_url}/repos/{historical_repository}", headers=self._headers)
                if historical.status_code == 200:
                    if canonical_id(historical, historical_repository) != numeric_id:
                        raise RuntimeError("historical repository identity conflicts")
                    return True
                if historical.status_code != 301:
                    raise RuntimeError("historical repository identity is unavailable")
                # A permanent move supplied by the trusted API is evidence.
                # Parse its numeric identity only; never follow this URL.
                try:
                    target = httpx.URL(historical.headers.get("location", ""))
                    api = httpx.URL(self._api_url)
                except (httpx.InvalidURL, ValueError) as exc:
                    raise RuntimeError("historical repository move is malformed") from exc
                expected_path = api.raw_path.rstrip(b"/") + f"/repositories/{numeric_id}".encode("ascii")
                if (target.scheme, target.host, target.port) != (api.scheme, api.host, api.port) or target.userinfo or target.query or target.fragment or target.raw_path != expected_path:
                    raise RuntimeError("historical repository move conflicts")
                return True
        except httpx.RequestError as exc:
            raise RuntimeError("repository identity request unavailable") from exc

    def _repository_read_redirect(self, response: httpx.Response) -> httpx.URL | None:
        """Recognize GitHub's permanent move to the same repository's ID route."""
        try:
            target = httpx.URL(response.headers.get("location", ""))
            api = httpx.URL(self._api_url)
        except (httpx.InvalidURL, ValueError):
            return None
        original = response.request.url
        if (target.scheme, target.host, target.port) != (api.scheme, api.host, api.port) or target.userinfo or target.fragment or target.query != original.query:
            return None
        prefix = httpx.URL(self._base).raw_path.split(b"?", 1)[0] + b"/"
        original_path = original.raw_path.split(b"?", 1)[0]
        if not original_path.startswith(prefix):
            return None
        api_path = api.raw_path.split(b"?", 1)[0].rstrip(b"/")
        expected_path = re.escape(api_path) + rb"/repositories/[1-9][0-9]*/" + re.escape(original_path[len(prefix) :])
        if re.fullmatch(expected_path, target.raw_path.split(b"?", 1)[0]) is None:
            return None
        return target

    def request(self, method: str, path: str, payload: dict[str, object] | None = None) -> GitDataResponse:
        """Read through one repository move; transport ambiguity remains an error."""
        try:
            with github_http_client(subsystem="git-data", api_origin=self._api_url, timeout=self._timeout, follow_redirects=False) as client:
                response = client.request(method, f"{self._base}/{path}", headers=self._headers, json=payload)
                if method == "GET" and response.status_code == 301:
                    redirected = self._repository_read_redirect(response)
                    if redirected is not None:
                        # The trusted API supplies the move; immutable source/run
                        # readback still decides whether the returned evidence matches.
                        response = client.request(method, redirected, headers=self._headers, json=payload)
        except httpx.RequestError as exc:
            raise RuntimeError("GitHub Git-data request unavailable") from exc
        try:
            data: object = response.json() if response.content else None
        except ValueError:
            data = None
        return GitDataResponse(response.status_code, data)


class InvalidSubIssueRelationshipError(ValueError):
    """GitHub definitively rejected the requested native Issue hierarchy."""


def parse_parent_issue_url_number(parent_issue_url: object) -> Optional[int]:
    """Return the stable Issue number encoded by a native parent URL."""
    match = re.search(r"/issues/(\d+)$", parent_issue_url) if isinstance(parent_issue_url, str) else None
    return int(match.group(1)) if match else None


class PartialPRChangedFilesError(RuntimeError):
    """Pagination failed after at least one page of changed-file records succeeded.

    ``partial_records`` retains every record already fetched so a caller can
    supply that successfully retrieved per-path evidence to a bounded
    completion round instead of discarding it alongside the failure.
    """

    def __init__(self, message: str, partial_records: List[Dict[str, Any]], failed_page: int, original_error: BaseException):
        super().__init__(message)
        self.partial_records = partial_records
        self.failed_page = failed_page
        self.original_error = original_error


_UNRESOLVE_REVIEW_THREAD_MUTATION = """
    mutation($threadId: ID!) {
      unresolveReviewThread(input: {threadId: $threadId}) {
        thread { id isResolved }
      }
    }
"""

_RESOLVE_REVIEW_THREAD_MUTATION = """
    mutation($threadId: ID!) {
      resolveReviewThread(input: {threadId: $threadId}) {
        thread { id isResolved }
      }
    }
"""


class ReviewThreadMutationUncertain(RuntimeError):
    """An unresolve transport outcome requires native readback before retry."""


class ReviewThreadAuthorizationRefusal(ValueError):
    """Positive structured refusal of one exact review-thread effect."""

    def __init__(self, thread_id: str, mutation_field: str = "unresolveReviewThread") -> None:
        self.thread_id = thread_id
        self.mutation_field = mutation_field
        super().__init__(f"GitHub refused {mutation_field} (FORBIDDEN); retry requires a verified sender change")


@dataclass
class ReviewThreadComment:
    """One comment within a PR review thread, in chronological order."""

    database_id: Optional[int] = None
    body: str = ""
    author_login: str = ""
    author_id: Optional[int] = None
    author_type: str = ""
    created_at: str = ""
    updated_at: str = ""
    in_reply_to_id: Optional[int] = None


@dataclass
class ReviewThread:
    id: str = ""
    is_resolved: bool = False
    is_outdated: bool = False
    comments: List["ReviewThreadComment"] = field(default_factory=list)
    comments_truncated: bool = False


@dataclass(frozen=True)
class PullRequestMergeRoutes:
    """Native closing and asynchronous merge routes on one observed product or planning PR."""

    repository: str
    pr_number: int
    head_sha: str
    closing_issues: tuple[tuple[str, int], ...]
    auto_merge: bool
    queued: bool


@dataclass(frozen=True)
class PullRequestRepairMetadata:
    """Authoritative live branch metadata needed to repair an existing PR."""

    head_ref: str
    head_sha: str
    base_ref: str


@dataclass(frozen=True)
class PullRequestRoutingMetadata:
    """Uncached PR identity and declaration used for repair-owner routing."""

    api_origin: str
    repository: str
    number: int
    state: str
    body: str
    head_repository: str
    head_ref: str
    head_sha: str
    author_login: Optional[str] = None


@dataclass(frozen=True)
class OpenGitHubIssue:
    """Issue identity and scheduling metadata needed by startup recovery."""

    number: int
    created_at: Optional[str] = None


@dataclass(frozen=True)
class OpenGitHubEntities:
    """Complete live entities returned by startup recovery enumeration."""

    issues: List[OpenGitHubIssue] = field(default_factory=list)
    pull_requests: List[int] = field(default_factory=list)


class InvalidOpenEntitiesObservation(RuntimeError):
    """Strict enumeration rejected malformed or incomplete GitHub evidence."""


# Safety bound for paginated comment listings (100 comments per page).
COMMENTS_MAX_PAGES = 50

# A bound prevents a malformed or cyclic Link header from looping forever. In
# strict mode, reaching the bound raises so lifecycle reconciliation fails
# closed rather than treating a partial timeline as authoritative.
TIMELINE_MAX_PAGES = 100

_local_storage = threading.local()


_cache_request_extensions: ContextVar[dict[str, object]] = ContextVar("github_cache_request_extensions", default={})


class _GitHubCacheTransport(SyncCacheTransport):
    """Keep wire timeouts/identity and credential variants across Hishel conversion."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.extensions.get("auto_coder_invalidate_issue_read") or request.headers.get("cache-control") == "no-cache":
            # Hishel keys ordinary GET entries by the SHA-256 of the full URL.
            # Remove known pre-mutation versions, including cached 404s, rather
            # than retaining them alongside a replacement with the same Date.
            key = hashlib.sha256(str(request.url).encode("utf-8")).hexdigest()
            for entry in self.storage.get_entries(key):
                self.storage.remove_entry(entry.id)
        extensions: dict[str, object] = {key: request.extensions[key] for key in ("timeout", "auto_coder_operation_id") if key in request.extensions}
        token = _cache_request_extensions.set(extensions)
        try:
            return super().handle_request(request)
        finally:
            _cache_request_extensions.reset(token)

    def request_sender(self, request: CacheRequest) -> CacheResponse:
        # Hishel's HTTPX adapter otherwise drops these request extensions.
        cast(dict[str, object], request.metadata).update(_cache_request_extensions.get())
        response = super().request_sender(request)
        # A private local cache must never reuse another credential's response,
        # including when the server omits these Vary fields.
        vary = response.headers.get("vary", "")
        if vary.strip() != "*":
            fields = [field.strip() for field in vary.split(",") if field.strip()]
            for header_field in ("Authorization", "Cookie"):
                if header_field.lower() not in {existing.lower() for existing in fields}:
                    fields.append(header_field)
            response.headers["vary"] = ", ".join(fields)
        return response


def get_caching_client(
    admission_hook: AdmissionHook | None = None,
    observation_hook: ObservationHook | None = None,
    subsystem: str = "ghapi",
) -> httpx.Client:
    """
    Returns a thread-local instance of a caching httpx client using hishel.
    This ensures that the SQLite connection (inside SyncSqliteStorage) is only used
    by the thread that created it.
    """
    configured_admission, configured_observation = boundary_hooks()
    admission_hook = admission_hook if admission_hook is not None else configured_admission
    observation_hook = observation_hook if observation_hook is not None else configured_observation
    # Hook-bearing clients are deliberately not shared: admission policy belongs
    # to one operation and must never leak to a later caller on the same thread.
    dedicated = admission_hook is not None or observation_hook is not None
    if dedicated or not hasattr(_local_storage, "client"):
        storage = SyncSqliteStorage(database_path=".cache/gh_cache.db")
        # Supplying a bare transport to SyncCacheClient bypasses Hishel entirely.
        # Keep admission on the wire side so a fresh cache hit needs no API slot.
        transport = _GitHubCacheTransport(
            next_transport=DiagnosticTransport(
                admission_hook=admission_hook,
                observation_hook=observation_hook,
                subsystem=subsystem,
            ),
            storage=storage,
            policy=SpecificationPolicy(cache_options=CacheOptions(shared=False)),
        )
        client = SyncCacheClient(storage=storage, transport=transport)
        if dedicated:
            return client
        _local_storage.client = client
    return _local_storage.client


def _finalize_caching_response(
    resp: httpx.Response,
    *,
    operation_id: str,
    subsystem: str,
    path_template: str,
    started: float,
    observation_hook: ObservationHook | None,
) -> GitHubRequestOutcome:
    """Deliver exactly one completion observation for a direct caching-client response.

    A wire attempt recorded on this thread since the matching ``begin_operation()``
    finalizes from that attempt, mirroring what ``get_ghapi_client()`` already does
    for its own requests. An empty pending-observation list means the response was
    satisfied entirely from local cache, with no real communication to complete;
    that is reported too (as diagnostic-only ``LOCAL_CACHE`` provenance) but never
    consumes or resolves a Governor reservation, since none was created for it.
    """
    wire_outcomes = take_wire_outcomes()
    if wire_outcomes:
        return finalize_response(resp, wire_outcomes[-1], observation_hook)
    origin = resp.request.url
    method = resp.request.method.upper()
    context = GitHubRequestContext(
        operation_id,
        f"cache-{operation_id}",
        subsystem,
        f"{origin.scheme}://{origin.host}",
        method,
        "read" if method in ("GET", "HEAD") else "mutation",
        path_template,
        cache_mode="normal",
    )
    base = GitHubRequestOutcome(
        context,
        resp.status_code,
        GitHubApiOutcome.SUCCESS,
        RequestProvenance.LOCAL_CACHE,
        DeliveryCertainty.HTTP_RESPONSE_RECEIVED,
        response_metadata(resp.headers),
        (time.monotonic() - started) * 1000,
    )
    return finalize_response(resp, base, observation_hook, "local_cache_hit")


def _finalize_caching_failure(observation_hook: ObservationHook | None, failure: BaseException) -> None:
    """Retain known wire headers when cache/body processing prevents a response.

    Consuming these observations does not decode a body or complete the caller's
    operation. Its original exception still escapes; no request is replayed.
    Nothing is inferred when the failure preceded a recorded wire response.
    """
    outcomes = take_wire_outcomes()
    if outcomes and isinstance(failure, (httpx.RequestError, httpx.StreamError)):
        # Preserve the original exception identity and prevent an enclosing
        # transport retry from replaying a request with received headers.
        setattr(failure, "_auto_coder_response_received", True)
    for outcome in outcomes:
        # Finalization is secondary to the request's already active failure.
        # Neither a diagnostic sink nor an observer may replace that exception
        # or cancellation. Attempt each boundary once, without replay or new
        # diagnostics that could expose the secondary exception's contents.
        try:
            log_outcome(outcome, "wire_response_before_cache_failure")
        except BaseException:
            pass
        if observation_hook:
            try:
                observation_hook(outcome)
            except BaseException:
                pass


def _caching_request(client: httpx.Client, method: str, url: str, *, path_template: str, subsystem: str = "ghapi", preserve_read_throttle: bool = False, **kwargs: Any) -> httpx.Response:
    """Perform one direct ``get_caching_client()`` request and resolve its reservation.

    ``get_ghapi_client()`` finalizes every request it sends through the shared
    cached-HTTP boundary. Every other caller that talks to ``get_caching_client()``
    directly must go through this helper instead of calling ``client.request``/
    ``get``/``post`` itself, or the real communication it performs is never
    reported back to the Governor and its reservation is left open indefinitely
    (surfacing as a spurious ``request_in_flight`` refusal on the next request to
    the same origin).
    """
    _, observation_hook = boundary_hooks()
    operation_id = str(uuid.uuid4())
    begin_operation()
    started = time.monotonic()
    extensions = dict(kwargs.pop("extensions", None) or {})
    extensions.setdefault("auto_coder_operation_id", operation_id)
    try:
        resp = client.request(method, url, extensions=extensions, **kwargs)
    except BaseException as exc:
        _finalize_caching_failure(observation_hook, exc)
        raise
    outcome = _finalize_caching_response(resp, operation_id=operation_id, subsystem=subsystem, path_template=path_template, started=started, observation_hook=observation_hook)
    # Parent reconciliation needs the actual classified response, rather than
    # a raw HTTPStatusError or an invented definitely-unsent refusal. Other
    # HTTP errors retain their existing caller-specific handling (notably 404).
    if preserve_read_throttle and method.upper() == "GET" and outcome.classification in {GitHubApiOutcome.PRIMARY_THROTTLED, GitHubApiOutcome.SECONDARY_THROTTLED, GitHubApiOutcome.THROTTLED}:
        raise GitHubRequestError(outcome)
    return resp


def retry_with_backoff(retries=3, backoff_in_seconds=1):
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            x = 0
            while True:
                try:
                    return func(*args, **kwargs)
                except (httpx.RequestError, httpx.StreamError, httpx.RemoteProtocolError, httpx.PoolTimeout) as e:
                    if getattr(e, "_auto_coder_response_received", False) or x == retries:
                        raise
                    sleep = backoff_in_seconds * 2**x
                    logger.warning(f"Network error in {func.__name__} ({e}), retrying in {sleep}s...")
                    time.sleep(sleep)
                    x += 1

        return wrapper

    return decorator


def _is_recognized_request_boundary_failure(exc: BaseException) -> bool:
    """Return whether an exception is a recognized GitHub request-boundary error.

    Both a raw ``httpx`` transport exception and any ``GitHubRequestError``
    (the shared diagnostic boundary's typed wrapper, covering transport
    failures and permanent API-level rejections such as an HTTP 500 alike)
    represent a definite outcome of actually attempting the request. An
    unrecognized exception type is treated as a genuine bug rather than a
    retrieval failure and is left to propagate untouched.
    """
    return isinstance(exc, (httpx.RequestError, httpx.StreamError, httpx.RemoteProtocolError, httpx.PoolTimeout, GitHubRequestError))


def _is_transient_transport_failure(exc: BaseException) -> bool:
    """Return whether a recognized request-boundary exception should be retried.

    ``GitHubRequestError`` also wraps permanent API-level rejections (an
    authentication failure, a forbidden response, a remote error). Only its
    ``TRANSPORT_FAILURE`` classification -- the shared diagnostic boundary's
    wrapper around a raw transport exception such as a connection failure --
    is retried; any other classification is not transient, so it is not worth
    retrying, though (per ``_is_recognized_request_boundary_failure``) it is
    still eligible to preserve already-retrieved records.
    """
    if isinstance(exc, (httpx.RequestError, httpx.StreamError, httpx.RemoteProtocolError, httpx.PoolTimeout)):
        return True
    if isinstance(exc, GitHubRequestError):
        return exc.outcome.classification is GitHubApiOutcome.TRANSPORT_FAILURE
    return False


def _paginate_pr_changed_files(pr_number: int, fetch_page: Callable[[int], Any]) -> List[Dict[str, Any]]:
    """Page through a PR's changed-file listing with per-page retry.

    Retrying only the page that actually failed (rather than restarting the
    whole pagination loop) means a transient failure on a later page cannot
    discard records a prior page already retrieved. A recognized
    request-boundary failure (whether retried to exhaustion, or not worth
    retrying at all, such as a permanent API-level rejection) raises
    ``PartialPRChangedFilesError`` carrying every record fetched so far, so a
    caller can still use that successfully retrieved per-path evidence
    instead of losing it alongside the failure. An unrecognized exception
    (a genuine bug rather than a retrieval failure) propagates untouched.
    """
    result: List[Dict[str, Any]] = []
    retries = 3
    backoff_in_seconds = 1
    for page in range(1, 4):  # Automated validation is capped at 300 files.
        attempt = 0
        while True:
            try:
                files = fetch_page(page)
                break
            except Exception as e:
                if not _is_recognized_request_boundary_failure(e):
                    raise
                if _is_transient_transport_failure(e) and attempt < retries:
                    sleep = backoff_in_seconds * 2**attempt
                    logger.warning(f"Network error fetching PR #{pr_number} changed files page {page} ({e}), retrying in {sleep}s...")
                    time.sleep(sleep)
                    attempt += 1
                    continue
                raise PartialPRChangedFilesError(
                    f"PR #{pr_number} changed-file pagination failed on page {page}: {e}",
                    partial_records=result,
                    failed_page=page,
                    original_error=e,
                ) from e
        if not isinstance(files, list):
            raise ValueError(f"PR #{pr_number} files response was not a list")
        result.extend(dict(item) for item in files if isinstance(item, dict))
        if len(files) < 100:
            break
    return result


def parse_parent_issue_number(body: Optional[str], current_issue_number: Optional[int] = None) -> Optional[int]:
    """Parse 'Parent-Issue: #<number>' from issue body text.

    Args:
        body: Issue body markdown/text
        current_issue_number: Optional issue number of the current issue being parsed.
            If specified and matches the parsed parent number, it is ignored (an issue
            cannot be its own parent).

    Returns:
        Optional[int]: The parsed parent issue number if found, or None.
    """
    if not body or not isinstance(body, str):
        return None

    match = re.search(r"(?i)\bparent[-_ ]issue:\s*#?(\d+)\b", issue_author_text(body))
    if match:
        try:
            parent_num = int(match.group(1))
            if current_issue_number is not None and parent_num == current_issue_number:
                return None
            return parent_num
        except ValueError:
            return None
    return None


import inspect


def _resolve_coroutine_synchronously(coro: Any, name: str) -> Any:
    """Resolve a coroutine returned in a synchronous context (e.g. an AsyncMock from tests).

    The coroutine is stepped exactly once. An exception raised inside the coroutine
    propagates unchanged; the coroutine is never awaited a second time, so the real
    error is not masked by "cannot reuse already awaited coroutine".
    """
    origin = getattr(coro, "cr_code", None)
    origin_desc = f"{coro!r} defined at {origin.co_filename}:{origin.co_firstlineno}" if origin else repr(coro)

    if inspect.getcoroutinestate(coro) != inspect.CORO_CREATED:
        # The same coroutine object was handed out for a second call (e.g. a Mock
        # with a fixed coroutine return_value). Its result is unrecoverable here.
        raise RuntimeError(f"{name}() returned an already-awaited coroutine ({origin_desc}); each call must return a fresh coroutine")

    try:
        coro.send(None)
    except StopIteration as e:
        return e.value
    # The coroutine suspended: it performs real async I/O and cannot be completed
    # in this synchronous context.
    coro.close()
    raise RuntimeError(f"{name}() returned a coroutine that requires a running event loop ({origin_desc}); it cannot be resolved synchronously")


class SafeGhApiProxy:
    """A proxy wrapper that intercepts GhApi calls and safely unwraps AsyncMock coroutines
    if they are accidentally returned in a synchronous context (e.g. from tests)."""

    def __init__(self, obj):
        self._obj = obj

    def __call__(self, *args, **kwargs):
        res = self._obj(*args, **kwargs)
        if inspect.iscoroutine(res):
            return _resolve_coroutine_synchronously(res, type(self._obj).__name__)
        return res

    def __getattr__(self, name):
        # Prevent infinite recursion for internal attributes
        if name in ("_obj",):
            raise AttributeError()

        attr = getattr(self._obj, name)

        # Don't wrap basic types or internal methods
        if type(attr) in (int, str, bool, list, dict, type(None)) or name.startswith("__"):
            return attr

        if callable(attr):

            def wrapper(*args, **kwargs):
                res = attr(*args, **kwargs)
                if inspect.iscoroutine(res):
                    return _resolve_coroutine_synchronously(res, name)
                return res

            return wrapper

        return SafeGhApiProxy(attr)


def get_ghapi_client(
    token: str = "",
    *,
    admission_hook: AdmissionHook | None = None,
    observation_hook: ObservationHook | None = None,
    subsystem: str = "ghapi",
    extra_headers: Mapping[str, str] | None = None,
    credential_source: Callable[[], "ControllerCredential"] | None = None,
) -> GhApi:
    """
    Returns a GhApi instance configured with hishel caching for GET requests.
    """
    configured_admission, configured_observation = boundary_hooks()
    effective_admission = admission_hook if admission_hook is not None else configured_admission
    effective_observation = observation_hook if observation_hook is not None else configured_observation
    # Explicit per-call hooks own a dedicated client. Process-wide controller
    # hooks are resolved by get_caching_client itself, retaining the ordinary
    # no-argument adapter contract used by callers and test transports.
    hook_client = get_caching_client(admission_hook, observation_hook, subsystem) if admission_hook is not None or observation_hook is not None else None

    class CachedGhApi(GhApi):
        def __call__(
            self,
            path: str,
            verb: Optional[str] = None,
            headers: Optional[Dict[str, Any]] = None,
            route: Optional[Dict[str, Any]] = None,
            query: Optional[Dict[str, Any]] = None,
            data=None,
            timeout=None,
            decode=True,
            *,
            max_response_bytes: int | None = None,
            max_download_seconds: float = 60.0,
        ):
            # Use the shared caching client
            client = hook_client or get_caching_client()
            # GhApi passes None when no timeout was specified. In HTTPX that
            # disables every timeout, potentially holding the shared API slot
            # forever while waiting for response headers.
            if timeout is None:
                timeout = 30.0

            if verb is None:
                verb = "POST" if data else "GET"

            # Build URL
            if path.startswith("http"):
                url = path
            else:
                url = f"{self.gh_host}{path}"

            # Merge headers
            headers = {**self.headers, **(headers or {})}
            # Installation credentials are deliberately selected at the final
            # adapter boundary, rather than when this long-lived GhApi object is
            # constructed.  Pagination and retries therefore cannot retain an
            # expired token or a token selected for another repository.
            if credential_source is not None:
                credential = credential_source()
                headers["Authorization"] = f"Bearer {credential.token}"

            if route:
                import urllib.parse

                for k, v in route.items():
                    # value quoting
                    v_str = urllib.parse.quote(str(v), safe="")
                    path = path.replace(f"{{{k}}}", v_str)
                # Re-evaluate URL after path interpolation
                if not path.startswith("http"):
                    url = f"{self.gh_host}{path}"
                else:
                    url = path

            # Only explicitly budgeted job logs opt into the archive transport.
            job_log = max_response_bytes is not None and _JOB_LOG_PATH.fullmatch(httpx.URL(url).path) is not None
            if verb == "GET" and (job_log or ("/attempts/" in url and _ATTEMPT_LOG_PATH.fullmatch(httpx.URL(url).path))):
                if query or data is not None:
                    raise ValueError("Unexpected attempt archive request arguments")
                with _attempt_download_diagnostics():
                    return _download_attempt_archive(url, headers, max_bytes=max_response_bytes if max_response_bytes is not None else 32 * 1024 * 1024, max_seconds=max_download_seconds, admission_hook=effective_admission, observation_hook=effective_observation, subsystem=subsystem, job_log=job_log)
            if max_response_bytes is not None:
                raise ValueError("Transfer budgets are supported only for attempt archives and job logs")

            # Handle data arg for httpx (json vs content)
            json_data = None
            content_data = None
            if data is not None:
                if isinstance(data, dict):
                    json_data = data
                else:
                    content_data = data

            # Use params=query for GET params
            operation_id = str(__import__("uuid").uuid4())
            begin_operation()
            started = time.monotonic()
            # A 307/308 would send a second POST outside the operator's one-send guard.
            retry_create = _publication_auth_required.get() and verb.upper() == "POST" and path.endswith("/pulls")
            try:
                resp = client.request(method=verb, url=url, headers=headers, content=content_data, json=json_data, params=query, follow_redirects=not retry_create, timeout=timeout, extensions={"auto_coder_operation_id": operation_id})
            except BaseException as exc:
                _finalize_caching_failure(effective_observation, exc)
                raise
            wire_outcomes = take_wire_outcomes()

            # A response without a transport observation was satisfied locally
            # by hishel. It is useful evidence, but never fresh quota evidence.
            if wire_outcomes:
                outcome = finalize_response(resp, wire_outcomes[-1], effective_observation)
            else:
                origin = httpx.URL(url)
                context = GitHubRequestContext(operation_id, f"cache-{operation_id}", subsystem, f"{origin.scheme}://{origin.host}", verb, "read" if verb in ("GET", "HEAD") else "mutation", path, cache_mode="normal")
                base = GitHubRequestOutcome(context, resp.status_code, GitHubApiOutcome.SUCCESS, RequestProvenance.LOCAL_CACHE, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, response_metadata(resp.headers), (time.monotonic() - started) * 1000)
                outcome = finalize_response(resp, base, effective_observation, "local_cache_hit")

            # Preserve headers before translating the typed failure.
            try:
                self.recv_hdrs = dict(resp.headers)
            except TypeError:
                # Non-httpx adapters may not expose an iterable header mapping.
                self.recv_hdrs = {}
            if outcome.classification is not GitHubApiOutcome.SUCCESS:
                raise GitHubRequestError(outcome)

            if retry_create and resp.is_redirect:
                # The captured POST supplies the diagnostics. A redirect body is not a PR receipt.
                raise RuntimeError("GitHub redirected the PR creation request")

            # ghapi expects parsed JSON or None
            if resp.status_code == 204 or (not resp.text and not resp.content):
                return None

            # Use GhApi-like return logic
            content_type = resp.headers.get("content-type", "")

            if decode:
                if "application/zip" in content_type or "application/octet-stream" in content_type:
                    return resp.content

                try:
                    return resp.json()
                except Exception:
                    pass
                return resp.text

            return resp

    # Note: GhApi.__init__ has no client parameter; CachedGhApi.__call__ obtains the
    # thread-local caching client itself via get_caching_client().
    #
    # ghapi must stay pinned below 2.0 (see pyproject.toml): ghapi>=2.0 rebuilds
    # GhApi on top of the `fastspec` package and defaults to async transports
    # (GhApi(sync=False), httpx.AsyncClient). Every call site in this codebase
    # invokes GhApi methods synchronously and never awaits them, so on ghapi>=2.0
    # attribute-style calls (api.<group>.<op>()) return unresolved coroutines
    # whose async httpx internals need a real running event loop -- driving them
    # synchronously raises sniffio.AsyncLibraryNotFoundError ("unknown async
    # library, or not in async context"). ghapi<2.0's GhApi.__call__ is the single
    # dispatch point all verb calls funnel through, which is what CachedGhApi
    # overrides below to inject the caching client.
    # SafeGhApiProxy dynamically forwards attribute access/calls to the wrapped
    # GhApi instance rather than subclassing it, so it isn't a real GhApi for
    # mypy; cast to preserve the GhApi-shaped return type for callers.
    api = CachedGhApi(token=token)
    if extra_headers:
        api.headers.update(dict(extra_headers))
    return cast(GhApi, SafeGhApiProxy(api))


def list_all_workflow_jobs(api: GhApi, owner: str, repo: str, run_id: int | str) -> list[dict]:
    """Read every latest-attempt job through the cached REST API boundary.

    Never return a partial listing when a later page is unavailable.
    """
    jobs: list[dict] = []
    page = 1
    per_page = 100
    while True:
        response = api.actions.list_jobs_for_workflow_run(owner, repo, run_id, per_page=per_page, page=page)
        page_jobs = response.get("jobs", [])
        total_count = response.get("total_count")
        jobs.extend(page_jobs)
        if isinstance(total_count, int):
            if len(jobs) >= total_count:
                return jobs
            if not page_jobs:
                raise RuntimeError(f"Incomplete workflow job listing for run {run_id}: {len(jobs)} of {total_count}")
        elif len(page_jobs) < per_page:
            return jobs
        page += 1


def evict_github_cache_by_pattern(pattern: str, db_path: str = ".cache/gh_cache.db") -> int:
    """Evict entries from Hishel HTTP cache whose request URL contains pattern.

    Returns the number of entries removed.
    """
    if not pattern:
        return 0
    if not os.path.exists(db_path):
        return 0
    try:
        storage = SyncSqliteStorage(database_path=db_path)
        with sqlite3.connect(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id FROM entries WHERE instr(data, ?) > 0 AND deleted_at IS NULL",
                (pattern.encode("utf-8"),),
            )
            ids = [uuid.UUID(bytes=row[0]) for row in cursor.fetchall()]
        for entry_id in ids:
            try:
                storage.remove_entry(entry_id)
            except Exception:
                with sqlite3.connect(db_path) as conn:
                    conn.execute("UPDATE entries SET deleted_at = ? WHERE id = ?", (time.time(), entry_id.bytes))
        if ids:
            logger.debug(f"Evicted {len(ids)} HTTP cache entries matching pattern='{pattern}'")
        return len(ids)
    except Exception as exc:
        logger.warning(f"Failed to evict HTTP cache for pattern '{pattern}': {exc}")
        return 0


def evict_github_ci_cache(head_sha: str, repo_name: str | None = None, db_path: str = ".cache/gh_cache.db") -> int:
    """Evict cached GitHub CI check-runs and workflow-runs responses for a head SHA upon webhook receipt."""
    if not head_sha:
        return 0
    return evict_github_cache_by_pattern(head_sha, db_path=db_path)


def evict_github_entity_cache(repo_name: str, entity_type: str, number: int, db_path: str = ".cache/gh_cache.db") -> int:
    """Evict cached HTTP responses for an issue or pull request upon webhook receipt."""
    if not repo_name or number <= 0:
        return 0
    subpath = "pulls" if entity_type == "pr" else "issues"
    pattern = f"{repo_name}/{subpath}/{number}"
    count = evict_github_cache_by_pattern(pattern, db_path=db_path)
    if entity_type == "pr":
        count += evict_github_cache_by_pattern(f"{repo_name}/issues/{number}", db_path=db_path)
    return count


def resolve_authoritative_item_type(github_client: Any, repo_name: str, item_number: int) -> str:
    """Establish an issue-like target's authoritative GitHub type, failing closed.

    This is the single implementation of the Issue-vs-PR dispatch guard. Every path
    that can start Issue implementation work (the shared candidate-dispatch boundary,
    explicit target_type="issue" requests, retry/resumption paths,
    and any other internal enqueue path) must call this before
    performing an Issue lifecycle side effect. A caller-supplied type is not
    authoritative on its own: GitHub's Issues API represents pull requests as
    issue-like objects. Only a validated lookup
    (``get_item_type_strict``) counts as authoritative; a client that cannot perform
    one has not established the type, so this fails closed (raises) rather than
    falling back to a cached ``get_issue()`` response that could be stale.
    """
    strict_type_getter = getattr(github_client, "get_item_type_strict", None)
    if strict_type_getter is None:
        raise ValueError(f"GitHub client does not implement an authoritative item-type lookup for {repo_name}#{item_number}")

    item_type = strict_type_getter(repo_name, item_number)
    if item_type not in ("issue", "pr"):
        raise ValueError(f"GitHub item type lookup was ambiguous for {repo_name}#{item_number}")
    return item_type


def is_implementation_ready(issue_snapshot: Dict[str, Any]) -> bool:
    """Return whether an authoritative Issue snapshot carries the readiness label."""
    labels = issue_snapshot.get("labels", [])
    if not isinstance(labels, list):
        return False
    return any(str(label.get("name", "") if isinstance(label, dict) else label).strip().lower() == IMPLEMENTATION_READY_LABEL for label in labels if isinstance(label, (dict, str)))


_publication_auth_required = ContextVar("publication_auth_required", default=False)


@contextmanager
def authenticated_publication() -> Iterator[None]:
    """Require a credential at every wire selection, including retries and pagination."""
    token = _publication_auth_required.set(True)
    try:
        yield
    finally:
        _publication_auth_required.reset(token)


def _next_pr_page(response: httpx.Response, resource: str, numeric_resource: str, page: int, last_page: int, query: str = "") -> tuple[str | None, int]:
    # httpx's permissive Link parser can silently discard malformed entries.
    # Never follow a supplied URL or lose the original state/head filters.
    retry = _publication_auth_required.get()
    if retry and response.status_code != 200:
        raise RuntimeError("Incomplete GitHub PR response")
    if retry and not query:
        query = "per_page=100"
    filters = dict(parse_qsl(query))
    links: dict[str, dict[str, str]] = {}
    for entry in response.headers["link"].split(",") if "link" in response.headers else ():
        match = re.fullmatch(r'\s*<([^<>\s]+)>;\s*rel="(next|prev|first|last)"\s*', entry)
        if match is None or match[2] in links:
            raise RuntimeError("GitHub PR pagination link was invalid")
        target, relation = match.groups()
        target_resource = target.split("?", 1)[0]
        params = parse_qsl(urlsplit(target).query, keep_blank_values=True, strict_parsing=True)
        values = dict(params)
        if (
            (target_resource != resource and re.fullmatch(numeric_resource, target_resource) is None)
            or "#" in target
            or not params
            or len(values) != len(params)
            or not re.fullmatch(r"[1-9][0-9]*", values.get("page", "1"))
            or not re.fullmatch(r"[1-9][0-9]*", values.get("per_page", "100"))
            or (query and values.get("per_page", "100") != filters["per_page"])
            or any(key not in {"page", "per_page"} and filters.get(key) != value for key, value in params)
        ):
            raise RuntimeError("GitHub PR pagination escaped its resource")
        links[relation] = values

    # CI correlation retains GitHub's validated positive page and per_page controls.
    following = links.get("next")
    if retry:
        if following and following.get("page") != str(page + 1):
            raise RuntimeError("GitHub PR pagination did not terminate safely")
        # A previously advertised page must not disappear into a partial negative.
        if "last" in links:
            advertised = int(links["last"].get("page", "1"))
            if advertised < page + int(bool(following)):
                raise RuntimeError("GitHub PR pagination was inconsistent")
            last_page = max(last_page, advertised)
        if not following and page < last_page:
            raise RuntimeError("GitHub PR pagination was incomplete")
        if following:
            following = {**filters, "page": str(page + 1)}
    return (f"{resource}?{urlencode(following)}" if following else None), last_page


def create_controller_client(
    repo_name: str,
    *,
    provided_token: str | None = None,
    auth_provider: "ControllerAuthProvider | None" = None,
    disable_labels: bool = False,
) -> "GitHubClient":
    """Create an injected repository client without mutating the legacy singleton.

    Startup selection intentionally remains with callers.  Supplying a provider
    is useful for composition and tests; otherwise the prerequisite selector
    chooses App mode when configured and the established personal mode when not.
    """
    if auth_provider is None:
        from ..github_controller_auth import select_controller_auth

        auth_provider = select_controller_auth(repo_name, provided_token=provided_token)
    return GitHubClient(disable_labels=disable_labels, auth_provider=auth_provider, repository=repo_name)


class GitHubClient:
    """GitHub API client for managing issues and pull requests using GhApi.

    Implements a thread-safe singleton pattern. Use get_instance() to get the singleton.
    """

    # Class variable to hold the singleton instance
    _instance = None

    # Class variable to hold the lock for thread-safety
    _lock = threading.Lock()

    def __init__(self, token: str = "", disable_labels: bool = False, *, auth_provider: "ControllerAuthProvider | None" = None, repository: str | None = None):
        """Initialize GitHub client with API token.

        Args:
            token: GitHub API token
            disable_labels: If True, all label operations are no-ops
        """
        self.token = token
        if auth_provider is not None and token:
            raise ValueError("Controller App authentication cannot be combined with a static token")
        if auth_provider is not None and not repository:
            raise ValueError("Controller App authentication requires a repository")
        self._auth_provider = auth_provider
        self._auth_repository = repository
        self.disable_labels = disable_labels
        self._initialized = True
        self._sub_issue_cache: Dict[Tuple[str, int], List[int]] = {}
        self._issue_read_lock = threading.Lock()
        self._issue_read_generation: dict[str, int] = {}
        self._issue_read_observed: dict[tuple[str, int, str], int] = {}
        self._controller_identity_cache: dict[str, "ControllerIdentity"] = {}

        # Memory cache for open issues to avoid re-fetching in loops
        self._open_issues_cache: Optional[List[Dict[str, Any]]] = None
        self._open_issues_cache_time: Optional[datetime] = None
        self._open_issues_cache_repo: Optional[str] = None
        self._open_issues_cache_lock = threading.Lock()

    def __new__(cls, *args: Any, **kwargs: Any) -> "GitHubClient":
        """Implement thread-safe singleton pattern."""
        return super().__new__(cls)

    @classmethod
    def get_instance(cls, token: Optional[str] = None, disable_labels: bool = False) -> "GitHubClient":
        """Get the singleton instance of GitHubClient."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    instance = cls.__new__(cls)
                    if token is None:
                        # Allow existing instance return without token if already initialized (for tests primarily?)
                        # But for safety, require token on first call.
                        raise ValueError("GitHub token is required on first call to get_instance()")
                    type(instance).__init__(instance, token, disable_labels)
                    cls._instance = instance
        return cls._instance

    @classmethod
    def reset_singleton(cls) -> None:
        """Reset the singleton instance."""
        with cls._lock:
            cls._instance = None

    def _credential_for(self, repo_name: str, required_permissions: Mapping[str, str]) -> "ControllerCredential":
        """Select one repository-bound credential for the next wire request."""
        from ..github_controller_auth import ControllerCredential

        auth_provider = getattr(self, "_auth_provider", None)
        auth_repository = getattr(self, "_auth_repository", None)
        if auth_provider is not None:
            if auth_repository is None or repo_name.casefold() != auth_repository.casefold():
                raise RuntimeError("Controller client repository binding mismatch")
            credential = auth_provider.credential_for(repo_name, required_permissions)
        else:
            credential = ControllerCredential(self.token, "personal", repository=repo_name, permissions=tuple(sorted(required_permissions.items())), snapshot_id="legacy")
        if _publication_auth_required.get() and not credential.token.strip():
            raise RuntimeError("Authenticated publication credential unavailable")
        return credential

    def configured_controller_app_id(self, repo_name: str) -> int | None:
        """Return the configured controller App ID without minting a credential."""
        from ..github_controller_auth import GitHubAppControllerAuth

        auth_provider = getattr(self, "_auth_provider", None)
        auth_repository = getattr(self, "_auth_repository", None)
        if auth_provider is None or not isinstance(auth_provider, GitHubAppControllerAuth):
            return None
        if auth_repository is None or repo_name.casefold() != auth_repository.casefold():
            raise RuntimeError("Controller client repository binding mismatch")
        return auth_provider.config.app_id

    def api_for(
        self,
        repo_name: str,
        *,
        required_permissions: Mapping[str, str] | None = None,
        subsystem: str = "ghapi",
        extra_headers: Mapping[str, str] | None = None,
        admission_hook: AdmissionHook | None = None,
        observation_hook: ObservationHook | None = None,
    ) -> GhApi:
        """Return renewable repository auth with optional operation-local hooks."""
        permissions = dict(required_permissions or {})
        return get_ghapi_client(
            self.token,
            subsystem=subsystem,
            extra_headers=extra_headers,
            admission_hook=admission_hook,
            observation_hook=observation_hook,
            credential_source=lambda: self._credential_for(repo_name, permissions),
        )

    def authority_key_for(self, repo_name: str, *, required_permissions: Mapping[str, str] | None = None) -> str:
        """Return the stable, non-secret authority namespace for an operation.

        Installation tokens are deliberately renewable.  CI caches and
        suppression records therefore key on the provider-issued authority,
        repository and effective permission scope rather than token bytes.
        """
        credential = self._credential_for(repo_name, dict(required_permissions or {}))
        if credential.mode == "personal":
            return hashlib.sha256(repr((credential.mode, credential.api_origin, repo_name, credential.permissions, credential.token)).encode("utf-8")).hexdigest()
        return credential.authority_key or hashlib.sha256(repr((credential.mode, credential.api_origin, repo_name, credential.permissions)).encode("utf-8")).hexdigest()

    @retry_with_backoff()
    def graphql_query(
        self,
        query: str,
        variables: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        *,
        repo_name: str | None = None,
        required_permissions: Mapping[str, str] | None = None,
        stale_rollback: bool = False,
        definitive_resolve: bool = False,
    ) -> Dict[str, Any]:
        """
        Executes a GraphQL query against the GitHub API using a caching client.

        Args:
            query: The GraphQL query string.
            variables: A dictionary of variables for the query.
            extra_headers: Optional extra headers to include in the request.
            stale_rollback: Preserve exact stale unresolve refusal/uncertainty for
                the durable recovery owner instead of retrying transport here.

        Returns:
            The JSON response from the API as a dictionary.

        Raises:
            httpx.HTTPStatusError: If the API returns a non-200 status code.
            ValueError: If the response contains GraphQL errors.
        """
        client = get_caching_client()
        url = "https://api.github.com/graphql"
        if repo_name is None and getattr(self, "_auth_provider", None) is not None:
            owner = variables.get("owner") if variables else None
            name = variables.get("name") if variables else None
            if isinstance(owner, str) and isinstance(name, str):
                repo_name = f"{owner}/{name}"
            else:
                raise ValueError("App-mode GraphQL requests require repository context")
        credential = self._credential_for(repo_name or "", required_permissions or {"metadata": "read"})
        headers = {
            "Authorization": f"bearer {credential.token}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)

        payload: Dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables

        try:
            response = _caching_request(client, "POST", url, headers=headers, json=payload, timeout=30, path_template="/graphql")
            response.raise_for_status()
            data = response.json()

            if "errors" in data:
                # Preserve only positive, exact mutation refusal evidence. HTTP
                # failures, mixed errors and message text are not authorization.
                errors = data["errors"]
                mutation_field = "unresolveReviewThread" if stale_rollback else "resolveReviewThread" if definitive_resolve else ""
                expected_mutation = _UNRESOLVE_REVIEW_THREAD_MUTATION if stale_rollback else _RESOLVE_REVIEW_THREAD_MUTATION
                if (
                    mutation_field
                    and "".join(query.split()) == "".join(expected_mutation.split())
                    and variables
                    and isinstance(variables.get("threadId"), str)
                    and response.status_code == 200
                    and not getattr(response, "from_cache", False)
                    and isinstance(errors, list)
                    and errors
                    and all(isinstance(error, dict) and error.get("type") == "FORBIDDEN" and error.get("path") == [mutation_field] for error in errors)
                    and (data.get("data") is None or data.get("data") == {mutation_field: None})
                ):
                    raise ReviewThreadAuthorizationRefusal(variables["threadId"], mutation_field)
                error_messages = [err.get("message", "Unknown error") for err in data["errors"]]
                logger.error(f"GraphQL query failed with errors: {', '.join(error_messages)}")
                # For cache debugging, log if the response was from cache
                if getattr(response, "from_cache", False):
                    logger.debug("GraphQL error response was served from cache.")
                raise ValueError(f"GraphQL query failed: {', '.join(error_messages)}")

            return data

        except (httpx.RequestError, httpx.StreamError) as exc:
            if stale_rollback and "".join(query.split()) == "".join(_UNRESOLVE_REVIEW_THREAD_MUTATION.split()):
                raise ReviewThreadMutationUncertain("Unresolve transport outcome is unknown; reconcile the exact native thread before retry") from exc
            logger.error(f"An unexpected error occurred during GraphQL query: {exc}")
            raise
        except httpx.HTTPStatusError as e:
            logger.error(f"GraphQL query failed with HTTP status {e.response.status_code}: {e.response.text}")
            raise
        except Exception as e:
            logger.error(f"An unexpected error occurred during GraphQL query: {e}")
            raise

    def clear_sub_issue_cache(self) -> None:
        """Clear the sub-issue cache."""
        self._sub_issue_cache.clear()

    def clear_open_issues_cache(self) -> None:
        """Clear the open issues memory cache."""
        with self._open_issues_cache_lock:
            self._open_issues_cache = None
            self._open_issues_cache_repo = None
            self._open_issues_cache_time = None

    def get_repository(self, repo_name: str) -> Any:
        """Get repository object by name (owner/repo).

        DEPRECATED: Returns a dict-like object from GhApi instead of PyGithub Repository.
        Prefer using direct API calls in other methods.
        """
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"metadata": "read"}, extra_headers={"Cache-Control": "no-cache"}) if self._auth_provider is not None else get_ghapi_client(self.token)
            return api.repos.get(owner, repo)
        except Exception as e:
            logger.error(f"Failed to get repository {repo_name}: {e}")
            raise

    def get_repository_visibility_strict(self, repo_name: str) -> dict:
        """Fetch repository metadata without redirects or cached visibility."""
        response = self._specification_display_request("GET", repo_name, "", {"metadata": "read"})
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Repository visibility response was malformed")
        return payload

    def patch_issue_body_once(self, repo_name: str, issue_number: int, body: str) -> int:
        """Send one Issue body PATCH without retrying or following a redirect."""
        with self._issue_read_mutation(repo_name):
            try:
                response = self._specification_display_request("PATCH", repo_name, f"/issues/{issue_number}", {"issues": "write"}, json={"body": body})
                return response.status_code
            finally:
                self.clear_open_issues_cache()

    def _specification_display_request(self, method: str, repo_name: str, suffix: str, permissions: Mapping[str, str], **kwargs: Any) -> httpx.Response:
        credential = self._credential_for(repo_name, permissions)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Cache-Control": "no-cache"}
        if credential.token:
            headers["Authorization"] = f"Bearer {credential.token}"
        with ExitStack() as resources:
            client = get_caching_client(subsystem="adopted-specification-display")
            if any(hook is not None for hook in boundary_hooks()):
                resources.callback(client.close)
            return _caching_request(
                client,
                method,
                f"https://api.github.com/repos/{repo_name}{suffix}",
                headers=headers,
                follow_redirects=False,
                timeout=30,
                path_template="/repos/{owner}/{repo}" + ("/issues/{number}" if suffix else ""),
                subsystem="adopted-specification-display",
                extensions={"auto_coder_invalidate_issue_read": True},
                **kwargs,
            )

    def get_repository_branch(self, repo_name: str, branch_name: str) -> Any:
        """Read branch metadata from the named repository without guessing."""
        try:
            owner, repo = repo_name.split("/", 1)
            api = self.api_for(repo_name, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"}) if self._auth_provider is not None else get_ghapi_client(self.token)
            return api.repos.get_branch(owner, repo, branch_name)
        except Exception as e:
            logger.error(f"Failed to get branch {repo_name}:{branch_name}: {e}")
            raise

    @retry_with_backoff()
    def get_open_entities_strict(self, repo_name: str) -> OpenGitHubEntities:
        """Enumerate every currently open Issue and PR without cached evidence.

        Startup recovery deliberately reads the two authoritative REST
        collections directly.  A malformed or incomplete page fails the whole
        operation; callers must not advertise reconciliation as complete from
        a partial result.
        """
        owner, repo = repo_name.split("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

        def credential_token(required_permissions: Mapping[str, str]) -> str:
            selector = getattr(self, "_credential_for", None)
            if callable(selector):
                return selector(repo_name, required_permissions).token
            token = getattr(self, "token", None)
            if not isinstance(token, str):
                raise RuntimeError("GitHub credential selection is unavailable")
            return token

        def enumerate_entities(entity_type: str) -> List[Any]:
            url: Optional[str] = f"https://api.github.com/repos/{owner}/{repo}/{entity_type}?state=open&per_page=100"
            entities: List[Any] = []
            visited_urls: set[str] = set()
            while url:
                if url in visited_urls or len(visited_urls) >= 1000:
                    raise InvalidOpenEntitiesObservation(f"GitHub open-{entity_type} pagination did not terminate safely")
                visited_urls.add(url)
                token = credential_token({"issues" if entity_type == "issues" else "pull_requests": "read"})
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                response = _strict_request("GET", url, headers=headers, follow_redirects=False, timeout=30)
                response.raise_for_status()
                try:
                    page = response.json()
                except json.JSONDecodeError as exc:
                    raise InvalidOpenEntitiesObservation(f"GitHub open-{entity_type} response was not valid JSON") from exc
                if not isinstance(page, list):
                    raise InvalidOpenEntitiesObservation(f"GitHub open-{entity_type} response was not a list")
                for item in page:
                    if not isinstance(item, dict) or not isinstance(item.get("number"), int):
                        raise InvalidOpenEntitiesObservation(f"GitHub open-{entity_type} response contained an invalid entity")
                    # GitHub's Issues collection also contains pull requests.
                    if entity_type == "issues" and "pull_request" in item:
                        continue
                    if entity_type == "issues":
                        created_at = item.get("created_at")
                        if created_at is not None and not isinstance(created_at, str):
                            raise InvalidOpenEntitiesObservation("GitHub open-issues response contained an invalid created_at")
                        entities.append(OpenGitHubIssue(number=item["number"], created_at=created_at))
                    else:
                        entities.append(item["number"])
                next_link = response.links.get("next", {})
                next_url = next_link.get("url") if isinstance(next_link, dict) else None
                if next_url is not None and not isinstance(next_url, str):
                    raise InvalidOpenEntitiesObservation(f"GitHub open-{entity_type} pagination link was invalid")
                url = next_url
            return entities

        return OpenGitHubEntities(
            issues=enumerate_entities("issues"),
            pull_requests=enumerate_entities("pulls"),
        )

    @retry_with_backoff()
    def get_open_issues(self, repo_name: str, limit: Optional[int] = None) -> List[Any]:
        """Get open issues from repository, sorted by creation date (oldest first).

        Returns a list of issue dicts (GhApi AttrDicts).
        """
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "read"}) if self._auth_provider is not None else get_ghapi_client(self.token)

            # Using list_for_repo to get issues.
            # Note: API returns PRs as issues too, need to filter if desired but standard list usually returns them?
            # get_issues in PyGithub does exclude PRs? No, it often includes them.
            # But the existing implementation filtered them intentionally!

            # GhApi doesn't support "oldest first" directly in list_for_repo arguments?
            # 'sort' param: created, updated, comments. Default: created.
            # 'direction' param: asc, desc. Default: desc.
            # We want asc (oldest first).

            # Pagination: we used to get all? or just some?
            # If limit is None, we might want all?
            # PyGithub's get_issues returns a PaginatedList.

            per_page = 100
            if limit and limit < 100:
                per_page = limit

            issues = api.issues.list_for_repo(owner, repo, state="open", sort="created", direction="asc", per_page=per_page)

            # Filter out PRs if they are present
            # Issues endpoint returns PRs with a "pull_request" key

            # GhApi returns a list-like object (L) or generator if pages?
            # list_for_repo is a simple call, returns one page unless paged() is used.
            # But we might need more pages?
            # For strict compatibility, we should probably fetch more if needed, but for now let's just use what we get or standard paging.
            # To simulate PyGithub's behavior of getting "all" (iterating), we'd need to loop or use paged.
            # Let's assume one page (100) is reasonable for "open" issues in most contexts, or implement simple paging.

            # Actually, `ghapi`'s `paged` utility is cleaner.
            # But let's start with simple fetch to avoid complexity if usage is low.
            # Implementation plan said "replace with GhApi equivalents".

            final_issues = []
            for issue in issues:
                if "pull_request" not in issue:
                    final_issues.append(issue)

            if limit and limit > 0:
                final_issues = final_issues[:limit]

            logger.info(f"Retrieved {len(final_issues)} open issues from {repo_name} (oldest first)")
            return final_issues

        except Exception as e:
            logger.error(f"Failed to get issues from {repo_name}: {e}")
            raise

    @retry_with_backoff()
    def get_open_pull_requests(self, repo_name: str, limit: Optional[int] = None) -> List[Any]:
        """Get open pull requests from repository, sorted by creation date (oldest first).

        Returns a list of PR dicts (GhApi AttrDicts).
        """
        try:
            owner, repo = repo_name.split("/")
            client = get_caching_client()
            headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

            per_page = min(limit, 100) if limit else 100
            url: Optional[str] = f"https://api.github.com/repos/{owner}/{repo}/pulls?state=open&sort=created&direction=asc&per_page={per_page}"

            pr_list: List[Any] = []
            visited_urls: set[str] = set()
            while url:
                if url in visited_urls or len(visited_urls) >= 1000:
                    raise RuntimeError("GitHub open-PR pagination did not terminate safely")
                visited_urls.add(url)
                credential = self._credential_for(repo_name, {"pull_requests": "read"})
                if credential.token:
                    headers["Authorization"] = f"Bearer {credential.token}"
                resp = _caching_request(client, "GET", url, headers=headers, path_template=f"/repos/{owner}/{repo}/pulls")
                resp.raise_for_status()
                page = resp.json()
                if not isinstance(page, list):
                    raise RuntimeError("GitHub open-PR response was not a list")
                pr_list.extend(page)
                if limit and len(pr_list) >= limit:
                    pr_list = pr_list[:limit]
                    break
                next_link = getattr(resp, "links", {}).get("next", {})
                next_url = next_link.get("url") if isinstance(next_link, dict) else None
                if next_url is not None and not isinstance(next_url, str):
                    raise RuntimeError("GitHub open-PR pagination link was invalid")
                url = next_url

            logger.info(f"Retrieved {len(pr_list)} open pull requests from {repo_name} (oldest first)")
            return pr_list

        except Exception as e:
            logger.error(f"Failed to get pull requests from {repo_name}: {e}")
            raise

    @retry_with_backoff()
    def get_open_pull_requests_strict(self, repo_name: str) -> List[Dict[str, Any]]:
        """Enumerate every open PR from live REST pages, bypassing caches."""
        return self._enumerate_pull_requests_strict(repo_name, "state=open&per_page=100")

    def get_pull_requests_for_head_strict(self, repo_name: str, head_repository: str, head_ref: str) -> list[dict[str, object]]:
        """Read all lifecycle states for the exact publication head, without cache."""
        head_owner, separator, head_name = head_repository.partition("/")
        if not separator or not head_owner or not head_name or not head_ref:
            raise ValueError("Exact publication head coordinates are required")
        query = urlencode({"state": "all", "head": f"{head_owner}:{head_ref}", "per_page": 100})
        return self._enumerate_pull_requests_strict(repo_name, query)

    def _enumerate_pull_requests_strict(self, repo_name: str, query: str) -> list[dict[str, object]]:
        owner, repo = repo_name.split("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        resource = f"https://api.github.com/repos/{owner}/{repo}/pulls"
        url: Optional[str] = f"{resource}?{query}"
        result: list[dict[str, object]] = []
        visited: set[str] = set()
        last_page = 0
        while url:
            if url in visited or len(visited) >= 1000:
                raise RuntimeError("GitHub PR pagination did not terminate safely")
            visited.add(url)
            credential = self._credential_for(repo_name, {"pull_requests": "read"})
            if credential.token:
                headers["Authorization"] = f"Bearer {credential.token}"
            response = _strict_request("GET", url, headers=headers, follow_redirects=False, timeout=30)
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
                raise RuntimeError("GitHub PR response was malformed")
            result.extend(page)
            if _publication_auth_required.get():
                url, last_page = _next_pr_page(response, resource, r"https://api\.github\.com/repositories/[1-9][0-9]*/pulls", len(visited), last_page, query)
            else:
                link = response.links.get("next", {})
                next_url = link.get("url") if isinstance(link, Mapping) else None
                if next_url is not None and not isinstance(next_url, str):
                    raise RuntimeError("GitHub PR pagination link was invalid")
                url = next_url
        return result

    @retry_with_backoff()
    def get_issue_timeline_strict(self, repo_name: str, issue_number: int) -> List[Dict[str, Any]]:
        """Read the complete live Issue timeline without the shared cache."""
        owner, repo = repo_name.split("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        url: Optional[str] = f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_number}/timeline?per_page=100"
        events: List[Dict[str, Any]] = []
        visited: set[str] = set()
        while url:
            if url in visited or len(visited) >= TIMELINE_MAX_PAGES:
                raise RuntimeError("GitHub Issue timeline pagination did not terminate safely")
            visited.add(url)
            credential = self._credential_for(repo_name, {"issues": "read"})
            if credential.token:
                headers["Authorization"] = f"Bearer {credential.token}"
            response = _strict_request("GET", url, headers=headers, follow_redirects=False, timeout=30)
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
                raise RuntimeError("GitHub Issue timeline response was malformed")
            events.extend(page)
            link = response.links.get("next", {})
            next_url = link.get("url") if isinstance(link, Mapping) else None
            if next_url is not None and not isinstance(next_url, str):
                raise RuntimeError("GitHub Issue timeline pagination link was invalid")
            url = next_url
        return events

    def get_pull_request(self, repo_name: str, pr_number: int) -> Optional[Any]:
        """Get a single pull request by number using REST API (cached).

        Returns an object compatible with dot usage (AttrDict).
        """
        from ..development_pr_admission import admitted_pr_read

        if admitted_pr_read(repo_name, pr_number):
            return self.get_pull_request_metadata_strict(repo_name, pr_number)
        try:
            owner, repo = repo_name.split("/")
            client = get_caching_client()
            headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            credential = self._credential_for(repo_name, {"pull_requests": "read"})
            if credential.token:
                headers["Authorization"] = f"Bearer {credential.token}"

            url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}"
            resp = _caching_request(client, "GET", url, headers=headers, path_template=f"/repos/{owner}/{repo}/pulls/{{id}}")
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.warning(f"Failed to get PR #{pr_number} from {repo_name}: {e}")
            return None

    @retry_with_backoff()
    def get_pull_request_numbers_for_commit(self, repo_name: str, commit_sha: str) -> List[int]:
        """Return PR numbers associated with a commit using GitHub's REST API."""
        owner, repo = repo_name.split("/")
        resource = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/commits/{quote(commit_sha, safe='')}/pulls"
        # GitHub documents numeric repository aliases in Link headers. No
        # repository ID is locally bound here; the alias supplies only pagination
        # controls, never the resource to which credentials or requests are sent.
        numeric_resource = r"https://api\.github\.com/repositories/[1-9][0-9]*" + re.escape(f"/commits/{quote(commit_sha, safe='')}/pulls")
        url: Optional[str] = f"{resource}?per_page=100"
        numbers: set[int] = set()
        visited_urls: set[str] = set()
        last_page = 0
        while url:
            if url in visited_urls or len(visited_urls) >= 1000:
                raise RuntimeError("GitHub associated-PR pagination did not terminate safely")
            visited_urls.add(url)
            headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            credential = self._credential_for(repo_name, {"pull_requests": "read"})
            if credential.token:
                headers["Authorization"] = f"Bearer {credential.token}"
            response = _strict_request("GET", url, headers=headers, follow_redirects=False, timeout=30)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise RuntimeError(f"GitHub did not return associated PRs for commit {commit_sha}")
            for item in payload:
                number = item.get("number") if isinstance(item, dict) else None
                if type(number) is not int or number <= 0:
                    raise RuntimeError("GitHub associated-PR response contained an invalid PR number")
                numbers.add(number)
            url, last_page = _next_pr_page(response, resource, numeric_resource, len(visited_urls), last_page)
        return sorted(numbers)

    @retry_with_backoff()
    def get_pull_request_metadata_strict(self, repo_name: str, pr_number: int) -> Any:
        """Fetch complete live PR metadata directly, bypassing every cache.

        Processing safety decisions need both the remote head and origin fields
        (notably ``body`` and ``user``).  A reduced issue-like representation is
        therefore not an acceptable substitute for this endpoint response.
        """
        owner, repo = repo_name.split("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        credential = self._credential_for(repo_name, {"pull_requests": "read"})
        if credential.token:
            headers["Authorization"] = f"Bearer {credential.token}"

        response = _strict_request(
            "GET",
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}",
            headers=headers,
            follow_redirects=False,
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        from ..development_pr_admission import require_admitted_pr_read

        require_admitted_pr_read(repo_name, pr_number, payload)
        if not isinstance(payload, dict) or payload.get("number") != pr_number:
            raise RuntimeError(f"GitHub did not return PR metadata for PR #{pr_number} in {repo_name}")
        return payload

    @retry_with_backoff()
    def get_branch_tip_sha_strict(self, repo_name: str, branch: str) -> str:
        """Read the exact branch ref through the uncached controller transport."""
        owner, repo = repo_name.split("/")
        if not owner or not repo or not branch or any(part in {"", ".", ".."} for part in branch.split("/")):
            raise ValueError("Cannot resolve an incomplete GitHub branch identity")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Cache-Control": "no-cache"}
        credential = self._credential_for(repo_name, {"contents": "read"})
        if credential.token:
            headers["Authorization"] = f"Bearer {credential.token}"
        resource = f"{quote(owner, safe='')}/{quote(repo, safe='')}/git/ref/heads/{quote(branch, safe='/')}"
        response = _strict_request("GET", f"https://api.github.com/repos/{resource}", headers=headers, follow_redirects=False, timeout=30)
        response.raise_for_status()
        payload = response.json()
        target = payload.get("object") if isinstance(payload, dict) and payload.get("ref") == f"refs/heads/{branch}" else None
        sha = target.get("sha") if isinstance(target, dict) and target.get("type") == "commit" else None
        if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{40}", sha) is None or sha == "0" * 40:
            raise RuntimeError(f"GitHub did not return an exact commit for {repo_name} refs/heads/{branch}")
        return sha

    @retry_with_backoff()
    def get_pull_request_head_sha_strict(self, repo_name: str, pr_number: int) -> str:
        """Fetch the current PR head SHA directly, bypassing every cache.

        Resolution-time safety checks must observe GitHub's live PR head and
        must fail closed on lookup or schema errors.  In particular, neither
        ``get_caching_client()`` nor ``get_ghapi_client()`` is suitable here,
        because both cache GET responses.
        """
        owner, repo = repo_name.split("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        credential = self._credential_for(repo_name, {"pull_requests": "read"})
        if credential.token:
            headers["Authorization"] = f"Bearer {credential.token}"

        url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}"
        response = _strict_request("GET", url, headers=headers, follow_redirects=False, timeout=30)
        response.raise_for_status()
        payload = response.json()
        head = payload.get("head") if isinstance(payload, dict) else None
        head_sha = head.get("sha") if isinstance(head, dict) else None
        from ..development_pr_admission import require_admitted_pr_read

        require_admitted_pr_read(repo_name, pr_number, payload)
        if not isinstance(head_sha, str) or not head_sha:
            raise RuntimeError(f"GitHub did not return a current head SHA for PR #{pr_number} in {repo_name}")
        return head_sha

    @retry_with_backoff()
    def get_pull_request_repair_metadata_strict(self, repo_name: str, pr_number: int) -> PullRequestRepairMetadata:
        """Fetch current repair branches and head directly, bypassing every cache."""
        owner, repo = repo_name.split("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        credential = self._credential_for(repo_name, {"pull_requests": "read"})
        if credential.token:
            headers["Authorization"] = f"Bearer {credential.token}"

        response = _strict_request(
            "GET",
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}",
            headers=headers,
            follow_redirects=False,
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        head = payload.get("head") if isinstance(payload, dict) else None
        base = payload.get("base") if isinstance(payload, dict) else None
        from ..development_pr_admission import require_admitted_pr_read

        require_admitted_pr_read(repo_name, pr_number, payload)
        head_ref = head.get("ref") if isinstance(head, dict) else None
        head_sha = head.get("sha") if isinstance(head, dict) else None
        base_ref = base.get("ref") if isinstance(base, dict) else None
        if not all(isinstance(value, str) and value for value in (head_ref, head_sha, base_ref)):
            raise RuntimeError(f"GitHub did not return complete current repair metadata for PR #{pr_number} in {repo_name}")
        return PullRequestRepairMetadata(
            head_ref=cast(str, head_ref),
            head_sha=cast(str, head_sha),
            base_ref=cast(str, base_ref),
        )

    @retry_with_backoff()
    def get_pull_request_routing_metadata_strict(self, repo_name: str, pr_number: int) -> PullRequestRoutingMetadata:
        """Fetch the authoritative PR declaration and complete target identity."""
        owner, repo = repo_name.split("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        credential = self._credential_for(repo_name, {"pull_requests": "read"})
        if credential.token:
            headers["Authorization"] = f"Bearer {credential.token}"
        api_origin = "https://api.github.com"
        response = _strict_request(
            "GET",
            f"{api_origin}/repos/{owner}/{repo}/pulls/{pr_number}",
            headers=headers,
            follow_redirects=False,
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        head = payload.get("head") if isinstance(payload, dict) else None
        head_repo = head.get("repo") if isinstance(head, dict) else None
        from ..development_pr_admission import require_admitted_pr_read

        require_admitted_pr_read(repo_name, pr_number, payload)
        raw_body = payload.get("body") if isinstance(payload, dict) else None
        values = {
            "state": payload.get("state") if isinstance(payload, dict) else None,
            # GitHub represents an empty PR description as JSON null. It is
            # equivalent to an empty body for marker-based routing.
            "body": "" if raw_body is None else raw_body,
            "head_repository": head_repo.get("full_name") if isinstance(head_repo, dict) else None,
            "head_ref": head.get("ref") if isinstance(head, dict) else None,
            "head_sha": head.get("sha") if isinstance(head, dict) else None,
        }
        if not all(isinstance(value, str) for value in values.values()) or not all(values[key] for key in ("state", "head_repository", "head_ref", "head_sha")):
            raise RuntimeError(f"GitHub did not return complete current routing metadata for PR #{pr_number} in {repo_name}")
        # Author-based authority requires the same numbered payload as a full strict read.
        user = payload.get("user") if payload.get("number") == pr_number else None
        login = user.get("login") if isinstance(user, dict) else None
        return PullRequestRoutingMetadata(
            api_origin,
            repo_name,
            pr_number,
            cast(str, values["state"]),
            cast(str, values["body"]),
            cast(str, values["head_repository"]),
            cast(str, values["head_ref"]),
            cast(str, values["head_sha"]),
            author_login=login if isinstance(login, str) else None,
        )

    @retry_with_backoff()
    def get_open_prs_json(self, repo_name: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Get open pull requests from repository using REST API (cached).

        Matches the output format expected by automation engine.
        Uses N+1 calls to fetch full details but leverages hishel cache to avoid rate limits
        on subsequent runs.
        """
        try:
            owner, repo = repo_name.split("/")
            client = get_caching_client()
            headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            credential = self._credential_for(repo_name, {"pull_requests": "read"})
            if credential.token:
                headers["Authorization"] = f"Bearer {credential.token}"

            per_page = min(limit, 100) if limit else 100
            list_url = f"https://api.github.com/repos/{owner}/{repo}/pulls?state=open&per_page={per_page}"

            list_resp = _caching_request(client, "GET", list_url, headers=headers, path_template=f"/repos/{owner}/{repo}/pulls")
            list_resp.raise_for_status()
            prs_summary = list_resp.json()

            all_prs: List[Dict[str, Any]] = []

            for pr_summary in prs_summary:
                try:
                    pr_num = pr_summary["number"] if isinstance(pr_summary, dict) else pr_summary.number
                    detail_url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}"
                    credential = self._credential_for(repo_name, {"pull_requests": "read"})
                    if credential.token:
                        headers["Authorization"] = f"Bearer {credential.token}"
                    detail_resp = _caching_request(client, "GET", detail_url, headers=headers, path_template=f"/repos/{owner}/{repo}/pulls/{{id}}")
                    detail_resp.raise_for_status()
                    pr_details = detail_resp.json()
                except Exception as e:
                    logger.warning(f"Failed to fetch details for PR #{pr_summary.get('number', 'unknown') if isinstance(pr_summary, dict) else getattr(pr_summary, 'number', 'unknown')}: {e}")
                    continue

                d = pr_details

                pr_data: Dict[str, Any] = {
                    "number": d.get("number"),
                    "title": d.get("title"),
                    "node_id": d.get("node_id"),
                    "body": d.get("body") or "",
                    "state": d.get("state", "").lower(),
                    "url": d.get("html_url"),
                    "created_at": d.get("created_at"),
                    "updated_at": d.get("updated_at"),
                    "draft": d.get("draft"),
                    "mergeable": d.get("mergeable"),
                    "head_branch": d.get("head", {}).get("ref"),
                    "head": {"ref": d.get("head", {}).get("ref"), "sha": d.get("head", {}).get("sha")},
                    "base_branch": d.get("base", {}).get("ref"),
                    "author": d.get("user", {}).get("login") if d.get("user") else None,
                    "author_id": d.get("user", {}).get("id") if d.get("user") else None,
                    "assignees": [a.get("login") for a in d.get("assignees", [])],
                    "labels": [lbl.get("name") for lbl in d.get("labels", [])],
                    "comments_count": d.get("comments", 0) + d.get("review_comments", 0),
                    "commits_count": d.get("commits", 0),
                    "additions": d.get("additions", 0),
                    "deletions": d.get("deletions", 0),
                    "changed_files": d.get("changed_files", 0),
                }
                all_prs.append(pr_data)

                if len(all_prs) >= limit:
                    break

            logger.info(f"Retrieved {len(all_prs)} open pull requests from {repo_name} via REST (cached)")
            return all_prs

        except Exception as e:
            logger.error(f"Failed to get open PRs via REST from {repo_name}: {e}")
            raise

    def _update_cached_issue(self, repo_name: str, issue_number: int, **kwargs: Any) -> None:
        """Update an issue in the memory cache.

        Args:
            repo_name: Repository name
            issue_number: Issue number to update
            **kwargs: Fields to update (if 'state' is 'closed', issue is removed)
        """
        with self._open_issues_cache_lock:
            # Only update if cache is valid and for the same repo
            if self._open_issues_cache is not None and self._open_issues_cache_repo == repo_name:
                # Find the issue
                for i, issue in enumerate(self._open_issues_cache):
                    if issue.get("number") == issue_number:
                        # If state is becoming closed, remove it
                        if kwargs.get("state") == "closed":
                            self._open_issues_cache.pop(i)
                            logger.debug(f"Removed closed issue #{issue_number} from cache")
                        else:
                            # Update fields
                            issue.update(kwargs)
                            logger.debug(f"Updated issue #{issue_number} in cache: {kwargs.keys()}")
                        return

    def _cached_open_issues(self, repo_name: str) -> Optional[list[dict]]:
        """Return the complete in-memory list only while its one-hour TTL is valid."""
        with self._open_issues_cache_lock:
            if self._open_issues_cache is not None and self._open_issues_cache_repo == repo_name and self._open_issues_cache_time and datetime.now() - self._open_issues_cache_time < timedelta(hours=1):
                logger.info(f"Returning cached open issues for {repo_name} (age: {datetime.now() - self._open_issues_cache_time})")
                return list(self._open_issues_cache)

        return None

    def get_open_issue_declarations(self, repo_name: str, limit: int = 100, labels: Optional[List[str]] = None) -> list[dict]:
        """Discover declarations through fresh caches without per-Issue enrichment.

        The persistent HTTP cache owns HTTP expiry/revalidation on a memory miss.
        Discovery bodies are hints; callers must strictly refresh related Issues
        before materializing relationships or authorizing implementation.
        """
        cached = self._cached_open_issues(repo_name) if not labels else None
        if cached is not None:
            return cached
        return self._list_open_issue_declarations(repo_name, limit, labels)

    def _list_open_issue_declarations(self, repo_name: str, limit: int, labels: Optional[List[str]]) -> list[dict]:
        """Read raw paginated Issue bodies through the persistent HTTP cache."""
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"issues": "read"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)

        # GitHub's Issues endpoint interleaves pull requests with Issues. Fetch
        # every page before filtering so a page filled by PRs cannot hide later
        # ordinary or urgent Issues or poison the complete-result cache.
        issues_summary = []
        page = 1
        while True:
            if labels:
                page_items = api.issues.list_for_repo(
                    owner,
                    repo,
                    state="open",
                    per_page=limit,
                    labels=",".join(labels),
                    page=page,
                )
            else:
                page_items = api.issues.list_for_repo(
                    owner,
                    repo,
                    state="open",
                    per_page=limit,
                    page=page,
                )
            issues_summary.extend(page_items)
            if len(page_items) < limit:
                break
            page += 1

        # Filter out Pull Requests (which are returned in issues list by REST API)
        raw_open_issues = [issue for issue in issues_summary if "pull_request" not in issue]
        return raw_open_issues

    @retry_with_backoff()
    def get_open_issues_json(self, repo_name: str, limit: int = 100, labels: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Get open issues from repository using REST API.

        Matches the output format expected by automation engine.
        Complete unfiltered results are cached for one hour. Label-filtered results bypass that
        cache and are not cached as though they represented every open Issue.
        Uses N+1 calls if necessary, but tries to stay efficient.
        Note: Sub-issues and Linked PRs via timeline are expensive to fetch via REST for all issues.
        We return empty lists for those fields in this implementation to respect the REST/caching requirement.
        """
        cached = self._cached_open_issues(repo_name) if not labels else None
        if cached is not None:
            return cached
        try:
            raw_open_issues = self._list_open_issue_declarations(repo_name, limit=limit, labels=labels)

            # Pass 1: Scan all open issues immediately for Parent-Issue relationships
            # This ensures parents with lower issue numbers (e.g. #10) know about their
            # sub-issues (e.g. #20, #30) before individual issue details are constructed.
            issue_parent_map: Dict[int, int] = {}
            parent_to_open_children: Dict[int, List[int]] = {}

            for i in raw_open_issues:
                nb = i.get("number")
                if not isinstance(nb, int):
                    continue

                parent_issue_id = None
                parent_issue_url = i.get("parent_issue_url")
                if parent_issue_url:
                    try:
                        parsed_id = int(parent_issue_url.split("/")[-1])
                        if parsed_id != nb:
                            parent_issue_id = parsed_id
                    except (ValueError, IndexError):
                        logger.warning(f"Failed to parse parent issue ID from URL: {parent_issue_url}")

                # If no native parent found, check body for Parent-Issue fallback metadata
                if parent_issue_id is None:
                    body_text = i.get("body") or ""
                    fallback_parent_id = parse_parent_issue_number(body_text, current_issue_number=nb)
                    if fallback_parent_id is not None and fallback_parent_id != nb:
                        try:
                            self.add_sub_issue(repo_name, fallback_parent_id, nb, sub_issue_id=i.get("id"))
                        except Exception as e:
                            logger.warning(f"Failed to promote fallback sub-issue #{nb} to parent #{fallback_parent_id}: {e}")
                        parent_issue_id = fallback_parent_id

                if parent_issue_id is not None and parent_issue_id != nb:
                    issue_parent_map[nb] = parent_issue_id
                    if parent_issue_id not in parent_to_open_children:
                        parent_to_open_children[parent_issue_id] = []
                    if nb not in parent_to_open_children[parent_issue_id]:
                        parent_to_open_children[parent_issue_id].append(nb)

            all_issues: List[Dict[str, Any]] = []

            # Pass 2: Construct extended issue data with pre-scanned parent/sub-issue information
            for i in raw_open_issues:
                nb = i["number"]

                # Fetch extended details via REST (N+1 calls, but cached via ETag)
                # linked_prs via native connections
                linked_prs_ids = self.get_connected_prs(repo_name, nb)

                # open_sub_issue_numbers via sub_issues endpoint + pre-scanned fallback sub-issues
                sub_issues_summary = i.get("sub_issues_summary")
                known_open_children = parent_to_open_children.get(nb, [])
                if sub_issues_summary and sub_issues_summary.get("total", 0) == 0 and not known_open_children:
                    open_sub_issues_ids = []
                else:
                    open_sub_issues_ids = self.get_open_sub_issues(repo_name, nb)

                # Merge pre-scanned children into open_sub_issues_ids
                if known_open_children:
                    open_sub_issues_ids = sorted(list(set(open_sub_issues_ids + known_open_children)))

                # Ensure open_sub_issues_ids never contains the issue itself
                open_sub_issues_ids = [sub_id for sub_id in open_sub_issues_ids if sub_id != nb]

                parent_issue_id = issue_parent_map.get(nb)

                issue_data: Dict[str, Any] = {
                    "number": nb,
                    "title": i["title"],
                    "body": i["body"] or "",
                    "state": i["state"],
                    "labels": [lbl["name"] for lbl in i["labels"]],
                    "assignees": [a["login"] for a in i["assignees"]],
                    "created_at": i["created_at"],
                    "updated_at": i["updated_at"],
                    "url": i["html_url"],
                    "author": i["user"]["login"] if i.get("user") else None,
                    "author_id": i["user"].get("id") if i.get("user") else None,
                    "comments_count": i["comments"],
                    # Extended fields populated via REST
                    "linked_prs": linked_prs_ids,
                    "has_linked_prs": bool(linked_prs_ids),
                    "open_sub_issue_numbers": open_sub_issues_ids,
                    "has_open_sub_issues": bool(open_sub_issues_ids),
                    "parent_number": parent_issue_id,
                    "parent_issue_number": parent_issue_id,
                    "linked_pr_numbers": linked_prs_ids,
                }

                all_issues.append(issue_data)

            # Synchronize parent <-> sub-issue relationships for all open issues
            issue_by_number = {item["number"]: item for item in all_issues if isinstance(item.get("number"), int)}
            for item in all_issues:
                p_num = item.get("parent_issue_number")
                if p_num is not None and p_num in issue_by_number and p_num != item["number"]:
                    parent_item = issue_by_number[p_num]
                    curr_open_sub_issues = list(parent_item.get("open_sub_issue_numbers") or [])
                    if item["number"] not in curr_open_sub_issues and item["number"] != p_num:
                        updated_sub_issues = sorted(list(set(curr_open_sub_issues + [item["number"]])))
                        updated_sub_issues = [s for s in updated_sub_issues if s != p_num]
                        parent_item["open_sub_issue_numbers"] = updated_sub_issues
                        parent_item["has_open_sub_issues"] = bool(updated_sub_issues)

            logger.info(f"Retrieved {len(all_issues)} open issues from {repo_name} via REST (cached) with extended details")

            # Only a complete response is suitable for the shared open-Issue cache.
            if not labels:
                with self._open_issues_cache_lock:
                    self._open_issues_cache = all_issues
                    self._open_issues_cache_repo = repo_name
                    self._open_issues_cache_time = datetime.now()

            return all_issues

        except Exception as e:
            logger.error(f"Failed to get open issues via REST from {repo_name}: {e}")
            raise

    @retry_with_backoff()
    def get_issue(self, repo_name: str, issue_number: int) -> Optional[Any]:
        """Get a single issue by number using REST API (cached).

        Returns an object compatible with dot usage (e.g. issue.title, issue.body)
        like GhApi's AttrDict.
        """
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "read"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)
            return api.issues.get(owner, repo, issue_number)
        except Exception as e:
            logger.warning(f"Failed to get issue #{issue_number} from {repo_name}: {e}")
            return None

    @retry_with_backoff()
    def get_issue_strict(self, repo_name: str, issue_number: int) -> Any:
        """Get an issue while preserving REST lookup failures for merge gates."""
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"issues": "read"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)
        return api.issues.get(owner, repo, issue_number)

    @retry_with_backoff()
    def get_item_type_strict(self, repo_name: str, item_number: int) -> str:
        """Return GitHub's authoritative type ("issue" or "pr") for an issue-like item.

        Type and body share the validated HTTP snapshot and its freshness policy.
        The presence of the ``pull_request`` field distinguishes a pull request.
        """
        item = self._get_issue_dispatch_snapshot_strict(repo_name, item_number)
        return "pr" if "pull_request" in item else "issue"

    @retry_with_backoff()
    def get_issue_dispatch_snapshot_strict(self, repo_name: str, item_number: int, *, fresh: bool = False) -> Dict[str, Any]:
        """Return a validated, cache-aware Issue API snapshot for dispatch gates.

        Fresh HTTP responses are reused; expired responses are revalidated using
        the shared cache policy before they can decide implementation admission.
        Keeping type and body together also prevents them from being observed from
        different Issue revisions between separate requests.
        """
        return self._get_issue_dispatch_snapshot_strict(repo_name, item_number, fresh=fresh)

    def invalidate_issue_reads_for_adjudication(self, repo_name: str) -> None:
        """Force the next contributing-Issue reads to revalidate with GitHub."""
        self._invalidate_issue_reads(repo_name)

    def _get_issue_dispatch_snapshot_strict(self, repo_name: str, item_number: int, *, fresh: bool = False) -> Dict[str, Any]:
        item = self._read_issue_resource(repo_name, item_number, fresh=fresh)
        if not isinstance(item, dict) or item.get("number") != item_number:
            raise ValueError(f"GitHub returned an ambiguous item for {repo_name}#{item_number}")
        return item

    def _invalidate_issue_reads(self, repo_name: str) -> None:
        """Require revalidation after a local write, including an ambiguous write."""
        with self._issue_read_lock:
            self._issue_read_generation[repo_name] = self._issue_read_generation.get(repo_name, 0) + 1

    @contextmanager
    def _issue_read_mutation(self, repo_name: str) -> Iterator[None]:
        """Fence reads both during a write and after its success or failure."""
        self._invalidate_issue_reads(repo_name)
        try:
            yield
        finally:
            self._invalidate_issue_reads(repo_name)

    def _read_issue_resource(self, repo_name: str, issue_number: int, relation: str = "", *, paginated: bool = False, absent_on_404: bool = False, fresh: bool = False) -> Any:
        """Reuse fresh HTTP evidence; revalidate expired or locally changed data.

        Strict readers preserve errors and payload validation. Strictness does
        not require sending the same GET again while its HTTP cache is fresh.
        Fresh reads revalidate each requested page independently of the repository
        generation. A mutation invalidates every page, including reverse dependency edges.
        """
        owner, repo = repo_name.split("/")
        key = (repo_name, issue_number, relation)
        with self._issue_read_lock:
            generation = self._issue_read_generation.get(repo_name, 0)
            revalidate = fresh or self._issue_read_observed.get(key, 0) != generation
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if revalidate:
            headers["Cache-Control"] = "no-cache"
        url = f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_number}"
        if relation:
            url += f"/{relation}"
        with ExitStack() as resources:
            client = get_caching_client(subsystem="controller-issue-read")
            if any(hook is not None for hook in boundary_hooks()):
                resources.callback(client.close)
            if paginated:
                resources.enter_context(paginated_github_reads())
            items: list[object] = []
            page = 1
            while True:
                if getattr(self, "_auth_provider", None) is not None:
                    credential = self._credential_for(repo_name, {"issues": "read"})
                    headers["Authorization"] = f"Bearer {credential.token}"
                response = _caching_request(
                    client,
                    "GET",
                    url,
                    headers=headers,
                    params={"per_page": 100, "page": page} if paginated else None,
                    timeout=30,
                    subsystem="controller-issue-read",
                    preserve_read_throttle=relation == "parent",
                    path_template="/repos/{owner}/{repo}/issues/{issue_number}" + (f"/{relation}" if relation else ""),
                    extensions={"auto_coder_invalidate_issue_read": revalidate},
                )
                if absent_on_404 and response.status_code == 404:
                    payload = None
                else:
                    response.raise_for_status()
                    payload = response.json()
                if not paginated:
                    break
                if not isinstance(payload, list):
                    raise ValueError(f"GitHub returned an ambiguous {relation} list for {repo_name}#{issue_number}")
                items.extend(payload)
                if len(payload) < 100:
                    payload = items
                    break
                page += 1
        with self._issue_read_lock:
            self._issue_read_observed[key] = generation
        return payload

    def get_issue_details(self, issue: Any) -> Dict[str, Any]:
        """Extract detailed information from an issue.

        Args:
            issue: GhApi issue object (AttrDict) or dict.
        """

        def get(obj, key, default=None):
            return getattr(obj, key, default) if not isinstance(obj, dict) else obj.get(key, default)

        # Handle nested objects which might be AttrDicts or dicts
        user = get(issue, "user")
        labels = get(issue, "labels") or []
        assignees = get(issue, "assignees") or []

        # Parse dates if needed, or pass through strings (GhApi returns strings)
        created_at = get(issue, "created_at")
        if hasattr(created_at, "isoformat"):
            created_at = created_at.isoformat()

        updated_at = get(issue, "updated_at")
        if hasattr(updated_at, "isoformat"):
            updated_at = updated_at.isoformat()

        parent_issue_number = get(issue, "parent_issue_number")
        if not isinstance(parent_issue_number, int):
            parent_issue_url = get(issue, "parent_issue_url")
            parent_issue_number = parse_parent_issue_url_number(parent_issue_url)

        return {
            "id": get(issue, "id"),
            "number": get(issue, "number"),
            "title": get(issue, "title"),
            "body": get(issue, "body") or "",
            "state": get(issue, "state"),
            "labels": [get(label, "name") for label in labels],
            "assignees": [get(a, "login") for a in assignees],
            "created_at": created_at,
            "updated_at": updated_at,
            "url": get(issue, "html_url"),
            "author": get(user, "login") if user else None,
            "author_id": get(user, "id") if user else None,
            "comments_count": get(issue, "comments"),
            "sub_issues_summary": get(issue, "sub_issues_summary"),
            "has_open_sub_issues": bool(get(issue, "has_open_sub_issues", False)),
            "open_sub_issue_numbers": list(get(issue, "open_sub_issue_numbers") or []),
            "parent_issue_number": parent_issue_number,
        }

    def get_pr_details(self, pr: Any) -> Dict[str, Any]:
        """Extract detailed information from a pull request.

        Args:
            pr: GhApi PR object (AttrDict) or dict.
        """

        def get(obj, key, default=None):
            if obj is None:
                return default
            return getattr(obj, key, default) if not isinstance(obj, dict) else obj.get(key, default)

        user = get(pr, "user")
        labels = get(pr, "labels") or []
        assignees = get(pr, "assignees") or []
        head = get(pr, "head")
        base = get(pr, "base")

        created_at = get(pr, "created_at")
        if hasattr(created_at, "isoformat"):
            created_at = created_at.isoformat()

        updated_at = get(pr, "updated_at")
        if hasattr(updated_at, "isoformat"):
            updated_at = updated_at.isoformat()

        return {
            "number": get(pr, "number"),
            "title": get(pr, "title"),
            "body": get(pr, "body") or "",
            "state": get(pr, "state"),
            "labels": [get(label, "name") for label in labels],
            "assignees": [get(a, "login") for a in assignees],
            "created_at": created_at,
            "updated_at": updated_at,
            "url": get(pr, "html_url"),
            "author": get(user, "login") if user else None,
            "author_id": get(user, "id") if user else None,
            "user": (
                {
                    "login": get(user, "login"),
                    "id": get(user, "id"),
                }
                if user
                else {}
            ),
            "head": {
                "ref": get(head, "ref"),
                "sha": get(head, "sha"),
                "repo": {"full_name": get(get(head, "repo"), "full_name")},
            },
            "base": {
                "ref": get(base, "ref"),
                "sha": get(base, "sha"),
                "repo": {"full_name": get(get(base, "repo"), "full_name")},
            },
            "head_branch": get(head, "ref"),
            "head_sha": get(head, "sha"),
            "base_branch": get(base, "ref"),
            "mergeable": get(pr, "mergeable"),
            "draft": get(pr, "draft"),
            "comments_count": get(pr, "comments"),
            "review_comments_count": get(pr, "review_comments"),
            "commits_count": get(pr, "commits"),
            "additions": get(pr, "additions"),
            "deletions": get(pr, "deletions"),
            "changed_files": get(pr, "changed_files"),
        }

    def find_pr_by_head_branch(self, repo_name: str, branch_name: str) -> Optional[Dict[str, Any]]:
        """Find an open PR by its head branch name.

        Args:
            repo_name: Repository name in format 'owner/repo'
            branch_name: Name of the head branch to search for

        Returns:
            PR details dict if found, None otherwise
        """
        try:
            if self._auth_provider is None:
                prs = self.get_open_pull_requests(repo_name)
                for pr in prs:
                    details = self.get_pr_details(pr)
                    if details.get("head", {}).get("ref") == branch_name:
                        return details
                return None
            return self._find_pr_by_head_branch(repo_name, branch_name, state="open")
        except Exception as e:
            logger.warning(f"Failed to search for PR with head branch '{branch_name}': {e}")
            return None

    def _find_pr_by_head_branch(self, repo_name: str, branch_name: str, *, state: str, fresh: bool = False) -> Optional[Dict[str, Any]]:
        owner, repo = repo_name.split("/")
        api = self.api_for(
            repo_name,
            required_permissions={"pull_requests": "read"},
            extra_headers={"Cache-Control": "no-cache"} if fresh else None,
        )
        page = 1
        while True:
            prs = api.pulls.list(owner, repo, state=state, head=f"{owner}:{branch_name}", per_page=100, page=page)
            if not prs:
                return None
            for pr in prs:
                details = self.get_pr_details(pr)
                if details.get("head", {}).get("ref") == branch_name:
                    logger.info(f"Found PR #{details.get('number')} with head branch '{branch_name}'")
                    return details
            if len(prs) < 100:
                return None
            page += 1

    def issue_publication_operator_strict(self, repo_name: str) -> str:
        """Authenticate a personal operator with current repository push permission.

        Installation credentials are controller authority, not an operator grant.
        No cached identity or permission can authorize manual adoption.
        """
        if self._auth_provider is not None:
            raise ValueError("Manual publication recovery requires personal operator authentication")
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, extra_headers={"Cache-Control": "no-cache"})
        user = api.users.get_authenticated()
        repository = api.repos.get(owner, repo)
        login = user.get("login")
        permissions = repository.get("permissions")
        if not isinstance(login, str) or not login or user.get("type") != "User" or repository.get("full_name") != repo_name or not isinstance(permissions, Mapping) or permissions.get("push") is not True:
            raise ValueError("Authenticated operator lacks current repository push permission")
        return login

    def get_issue_publication_pr_strict(self, repo_name: str, branch_name: str, pr_number: int) -> Mapping[str, object]:
        """Read exactly one open native PR for recovery, rejecting ambiguity."""
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, extra_headers={"Cache-Control": "no-cache"})
        matches = []
        page = 1
        while True:
            prs = api.pulls.list(owner, repo, state="open", head=f"{owner}:{branch_name}", per_page=100, page=page)
            matches.extend(prs)
            if len(prs) < 100:
                break
            page += 1
        if len(matches) != 1 or matches[0].get("number") != pr_number:
            raise ValueError("Recovery requires one unambiguous existing open PR")
        return self.get_pr_details(api.pulls.get(owner, repo, pr_number))

    def get_direct_successor_tree_strict(self, repo_name: str, original: str, head: str) -> str:
        """Read the native, nonempty single-parent edge and its exact target tree."""
        if original == head or any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (original, head)):
            raise ValueError("Expected two distinct publication commits")
        credential = self._credential_for(repo_name, {"contents": "read"})
        headers = {"Authorization": f"Bearer {credential.token}", "Accept": "application/vnd.github+json", "Cache-Control": "no-cache"}
        response = _strict_request("GET", f"https://api.github.com/repos/{repo_name}/compare/{original}...{head}", headers=headers, follow_redirects=False, timeout=30)
        response.raise_for_status()
        comparison = response.json()
        commits = comparison["commits"]
        if (
            comparison["status"] != "ahead"
            or any(type(comparison[key]) is not int or comparison[key] != expected for key, expected in (("ahead_by", 1), ("behind_by", 0), ("total_commits", 1)))
            or comparison["base_commit"]["sha"] != original
            or comparison["merge_base_commit"]["sha"] != original
            or not isinstance(commits, list)
            or len(commits) != 1
            or commits[0]["sha"] != head
            or [parent["sha"] for parent in commits[0]["parents"]] != [original]
        ):
            raise ValueError("No unambiguous direct native publication successor")
        previous = comparison["base_commit"]["commit"]["tree"]["sha"]
        tree = commits[0]["commit"]["tree"]["sha"]
        if previous == tree or any(not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid) for oid in (previous, tree)):
            raise ValueError("No distinct native successor tree")
        return tree

    def require_pr_publication_descendant_strict(self, repo_name: str, original: str, head: str) -> None:
        """Prove a continued managed PR head without relabeling its publication."""
        if any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (original, head)):
            raise ValueError("Publication lineage requires exact native commits")
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
        comparison = api.repos.compare_commits(owner, repo, f"{original}...{head}")
        base, merge_base, commits = comparison.get("base_commit"), comparison.get("merge_base_commit"), comparison.get("commits")
        if (
            comparison.get("status") != "ahead"
            or comparison.get("behind_by") != 0
            or type(comparison.get("ahead_by")) is not int
            or comparison["ahead_by"] <= 0
            or not isinstance(base, Mapping)
            or base.get("sha") != original
            or not isinstance(merge_base, Mapping)
            or merge_base.get("sha") != original
            or not isinstance(commits, list)
            or not commits
            or commits[-1].get("sha") != head
        ):
            raise ValueError("Current head has no verified native lineage from the recovered publication")

    def find_pr_by_head_branch_strict(self, repo_name: str, branch_name: str) -> Optional[Dict[str, Any]]:
        """Find an open or closed head-branch PR, propagating lookup failures."""
        if self._auth_provider is None:
            owner, repo = repo_name.split("/")
            api = get_ghapi_client(self.token, extra_headers={"Cache-Control": "no-cache"})
            page = 1
            while True:
                prs = api.pulls.list(owner, repo, state="all", head=f"{owner}:{branch_name}", per_page=100, page=page)
                if not prs:
                    return None
                for pr in prs:
                    details = self.get_pr_details(pr)
                    if details.get("head", {}).get("ref") == branch_name:
                        return details
                if len(prs) < 100:
                    return None
                page += 1
        return self._find_pr_by_head_branch(repo_name, branch_name, state="all", fresh=True)

    def _get_issue_timeline(
        self,
        repo_name: str,
        issue_number: int,
        raise_on_error: bool = False,
    ) -> List[Dict[str, Any]]:
        """Get timeline for an issue using GitHub REST API.

        Endpoint: /repos/{owner}/{repo}/issues/{issue_number}/timeline
        """
        try:
            owner, repo = repo_name.split("/")
            client = get_caching_client()

            url = f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_number}/timeline?per_page=100"
            headers = {
                "Authorization": f"bearer {self.token}",
                "Accept": "application/vnd.github.v3+json",
                # "X-GitHub-Api-Version": "2022-11-28" # Standard API
            }

            events: List[Dict[str, Any]] = []
            visited_urls = set()
            for _page in range(TIMELINE_MAX_PAGES):
                if url in visited_urls:
                    raise RuntimeError(f"Issue #{issue_number} timeline pagination repeated URL: {url}")
                visited_urls.add(url)

                response = _caching_request(client, "GET", url, headers=headers, path_template=f"/repos/{owner}/{repo}/issues/{issue_number}/timeline")
                response.raise_for_status()
                page_events = response.json()
                if not isinstance(page_events, list) or not all(isinstance(event, dict) for event in page_events):
                    raise ValueError(f"Issue #{issue_number} timeline returned invalid page data")
                events.extend(page_events)

                links = response.links
                next_link = links.get("next") if isinstance(links, Mapping) else None
                next_url = next_link.get("url") if isinstance(next_link, Mapping) else None
                if not isinstance(next_url, str) or not next_url:
                    return events
                url = next_url

            raise RuntimeError(f"Issue #{issue_number} timeline exceeded {TIMELINE_MAX_PAGES} pages")

        except Exception as e:
            logger.warning(f"Failed to get timeline for issue #{issue_number}: {e}")
            if raise_on_error:
                raise
            return []

    _CONNECTED_PRS_QUERY = """
    query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
      repository(owner: $owner, name: $name) {
        issue(number: $number) {
          closedByPullRequestsReferences(first: 50, after: $cursor, includeClosedPrs: true) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              number
              repository {
                owner {
                  login
                }
                name
              }
            }
          }
        }
      }
    }
    """

    def get_connected_prs(self, repo_name: str, issue_number: int, strict: bool = False) -> List[int]:
        """Return unique repository-local PR numbers natively connected to this Issue.

        A native connection is a GitHub-tracked "closes" relationship: either a
        manually established Issue/PR Development link or a recognized PR-body
        closing association (``closedByPullRequestsReferences``). An ordinary
        mention or historical cross-reference event is never connection
        evidence and is not consulted here.

        With ``strict=True``, evidence is read fresh (bypassing reusable cached
        responses) across every page required for a complete result; any
        unreadable, partial, or ambiguous response raises instead of returning
        an incomplete list. With ``strict=False`` a lookup failure is logged and
        an empty list is returned as a non-authoritative diagnostic fallback.
        """
        try:
            return self._get_connected_prs(repo_name, issue_number, strict=strict)
        except Exception as e:
            logger.error(f"Failed to get connected PRs for issue #{issue_number}: {e}")
            if strict:
                raise
            return []

    @retry_with_backoff()
    def _get_connected_prs(self, repo_name: str, issue_number: int, strict: bool) -> List[int]:
        owner, repo = repo_name.split("/")
        numbers: set[int] = set()
        cursor: Optional[str] = None
        for _page in range(TIMELINE_MAX_PAGES):
            variables = {"owner": owner, "name": repo, "number": issue_number, "cursor": cursor}
            response = self._connected_prs_graphql_request(variables, strict=strict)
            if "errors" in response:
                error_messages = [err.get("message", "Unknown error") for err in response["errors"]]
                raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} returned GraphQL errors: {', '.join(error_messages)}")
            issue_data = response.get("data", {}).get("repository", {}).get("issue")
            if not isinstance(issue_data, dict):
                raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} did not resolve the Issue")
            connection = issue_data.get("closedByPullRequestsReferences")
            if not isinstance(connection, dict):
                raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} did not contain the connection")
            nodes = connection.get("nodes")
            if not isinstance(nodes, list):
                raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} returned an invalid node list")
            for node in nodes:
                local_number = self._validate_connected_pr_node(repo_name, issue_number, node)
                if local_number is not None:
                    numbers.add(local_number)
            page_info = connection.get("pageInfo")
            if not isinstance(page_info, dict):
                raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} did not contain page info")
            if not page_info.get("hasNextPage"):
                return sorted(numbers)
            cursor = page_info.get("endCursor")
            if not isinstance(cursor, str) or not cursor:
                raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} claimed another page without a cursor")
        raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} exceeded {TIMELINE_MAX_PAGES} pages")

    @staticmethod
    def _validate_connected_pr_node(repo_name: str, issue_number: int, node: object) -> Optional[int]:
        """Validate one connected-PR node, returning its local number or ``None`` if foreign.

        A confirmed foreign-repository PR is excluded rather than treated as an
        error, and must never be conflated with a same-numbered local PR.
        """
        if not isinstance(node, dict):
            raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} returned an invalid PR node")
        number = node.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} returned an invalid PR number")
        repository = node.get("repository")
        if not isinstance(repository, dict):
            raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} PR #{number} had no repository identity")
        owner_field = repository.get("owner")
        node_owner = owner_field.get("login") if isinstance(owner_field, dict) else None
        node_name = repository.get("name")
        if not isinstance(node_owner, str) or not node_owner or not isinstance(node_name, str) or not node_name:
            raise RuntimeError(f"Connected-PR lookup for issue #{issue_number} PR #{number} had an ambiguous repository identity")
        expected_owner, expected_name = repo_name.split("/")
        if node_owner.lower() != expected_owner.lower() or node_name.lower() != expected_name.lower():
            return None
        return number

    def _connected_prs_graphql_request(self, variables: Dict[str, Any], strict: bool) -> Dict[str, Any]:
        """Issue one connected-PR GraphQL request, bypassing the cache when strict."""
        repo_name = f"{variables['owner']}/{variables['name']}"
        if not strict:
            return self.graphql_query(self._CONNECTED_PRS_QUERY, variables, repo_name=repo_name, required_permissions={"issues": "read", "pull_requests": "read"})
        return self._issue_pr_graphql_request_strict(repo_name, self._CONNECTED_PRS_QUERY, variables)

    def _issue_pr_graphql_request_strict(self, repo_name: str, query: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        credential = self._credential_for(repo_name, {"issues": "read", "pull_requests": "read"})
        headers = {
            "Authorization": f"bearer {credential.token}",
            "Content-Type": "application/json",
        }
        payload = {"query": query, "variables": variables}
        with github_http_client(subsystem="controller-strict") as client:
            response = client.post("https://api.github.com/graphql", headers=headers, json=payload, timeout=30)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("Expected a complete GraphQL response object")
        return data

    _PR_MERGE_ROUTES_QUERY = """
    query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
      repository(owner: $owner, name: $name) {
        nameWithOwner
        pullRequest(number: $number) {
          number repository { nameWithOwner } headRefOid updatedAt
          autoMergeRequest(includeStack: true) { __typename }
          mergeQueueEntry { __typename }
          closingIssuesReferences(first: 100, after: $cursor) {
            totalCount pageInfo { hasNextPage endCursor }
            nodes { number repository { nameWithOwner } }
          }
        }
      }
    }
    """

    def get_pr_merge_routes_strict(self, repo_name: str, pr_number: int) -> PullRequestMergeRoutes:
        """Read all repository-qualified closers and pending merge routes from fresh native PR pages."""
        repo_pattern = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
        if not re.fullmatch(repo_pattern, repo_name) or type(pr_number) is not int or pr_number <= 0:
            raise ValueError("Invalid repository or pull request identity for merge routes")
        owner, name = repo_name.split("/")
        cursor = None
        cursors: set[str] = set()
        issues: dict[tuple[str, int], tuple[str, int]] = {}
        snapshot: tuple[str, str, str, bool, bool, int] | None = None
        for _ in range(TIMELINE_MAX_PAGES):
            variables = {"owner": owner, "name": name, "number": pr_number, "cursor": cursor}
            page = self._issue_pr_graphql_request_strict(repo_name, self._PR_MERGE_ROUTES_QUERY, variables)
            if page.get("errors") or not isinstance(page.get("data"), dict):
                raise RuntimeError("GitHub returned incomplete PR merge routes")
            repository = page["data"].get("repository")
            pr = repository.get("pullRequest") if isinstance(repository, dict) else None
            if not isinstance(pr, dict) or type(pr.get("number")) is not int or pr["number"] != pr_number:
                raise RuntimeError("GitHub returned a different or unavailable PR for merge routes")
            native_repo = repository.get("nameWithOwner")
            pr_repo = pr.get("repository")
            if not isinstance(native_repo, str) or native_repo.casefold() != repo_name.casefold() or not isinstance(pr_repo, dict) or pr_repo.get("nameWithOwner") != native_repo:
                raise RuntimeError("GitHub returned a different repository for PR merge routes")
            head, updated = pr.get("headRefOid"), pr.get("updatedAt")
            if not isinstance(head, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", head) or not isinstance(updated, str) or not updated:
                raise RuntimeError("GitHub returned an invalid PR merge route revision")
            if "autoMergeRequest" not in pr or "mergeQueueEntry" not in pr:
                raise RuntimeError("GitHub omitted asynchronous merge routes")
            auto_merge, queued = pr["autoMergeRequest"], pr["mergeQueueEntry"]
            if auto_merge not in (None, {"__typename": "AutoMergeRequest"}) or queued not in (None, {"__typename": "MergeQueueEntry"}):
                raise RuntimeError("GitHub returned ambiguous asynchronous merge routes")
            connection = pr.get("closingIssuesReferences")
            if not isinstance(connection, dict):
                raise RuntimeError("GitHub omitted the closing issue connection")
            total, nodes, page_info = connection.get("totalCount"), connection.get("nodes"), connection.get("pageInfo")
            if type(total) is not int or total < 0 or not isinstance(nodes, list) or not isinstance(page_info, dict) or type(page_info.get("hasNextPage")) is not bool:
                raise RuntimeError("GitHub returned incomplete closing issue pagination")
            current = (native_repo, head, updated, auto_merge is not None, queued is not None, total)
            if snapshot is not None and snapshot != current:
                raise RuntimeError("PR merge routes changed during pagination")
            snapshot = current
            for node in nodes:
                if not isinstance(node, dict) or not isinstance(node.get("repository"), dict):
                    raise RuntimeError("GitHub omitted the repository-qualified closing issue")
                number = node.get("number")
                issue_repo = node["repository"].get("nameWithOwner")
                if type(number) is not int or number <= 0 or not isinstance(issue_repo, str) or not re.fullmatch(repo_pattern, issue_repo):
                    raise RuntimeError("GitHub returned an invalid closing issue identity")
                key = (issue_repo.casefold(), number)
                if key in issues:
                    raise RuntimeError("GitHub returned overlapping closing issue pages")
                issues[key] = (issue_repo, number)
            if not page_info["hasNextPage"]:
                if len(issues) != total:
                    raise RuntimeError("GitHub returned an incomplete closing issue set")
                return PullRequestMergeRoutes(native_repo, pr_number, head, tuple(issues[key] for key in sorted(issues)), auto_merge is not None, queued is not None)
            cursor = page_info.get("endCursor")
            if not nodes or not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise RuntimeError("GitHub returned a missing or repeated closing issue cursor")
            cursors.add(cursor)
        raise RuntimeError("GitHub closing issue pagination exceeded its limit")

    def get_pr_closing_issues(self, repo_name: str, pr_number: int) -> List[int]:
        """Get issues that will be closed by this PR via GraphQL.

        Note:
            GitHub REST API (v3) cannot retrieve closing issues directly, so we use GraphQL.

        Args:
            repo_name: Repository name (owner/repo)
            pr_number: Pull request number

        Returns:
            List of issue numbers that this PR closes.
        """
        try:
            owner, repo = repo_name.split("/")
            query = """
            query($owner: String!, $name: String!, $number: Int!) {
              repository(owner: $owner, name: $name) {
                pullRequest(number: $number) {
                  closingIssuesReferences(first: 20) {
                    nodes {
                      number
                    }
                  }
                }
              }
            }
            """

            variables = {"owner": owner, "name": repo, "number": pr_number}

            response = self.graphql_query(query, variables)

            if not response or "data" not in response:
                return []

            pr_data = response.get("data", {}).get("repository", {}).get("pullRequest", {})
            if not pr_data:
                return []

            closing_issues = pr_data.get("closingIssuesReferences", {}).get("nodes", [])
            return [issue["number"] for issue in closing_issues if issue]

        except Exception as e:
            logger.error(f"Failed to get closing issues for PR #{pr_number}: {e}")
            return []

    def get_pr_review_threads(self, repo_name: str, pr_number: int) -> List[ReviewThread]:
        """Get review threads for a pull request via GraphQL.

        Args:
            repo_name: Repository name (owner/repo)
            pr_number: Pull request number

        Returns:
            List of ReviewThread dataclass instances.
        """
        try:
            return self._get_pr_review_threads(repo_name, pr_number)
        except Exception as e:
            logger.error(f"Failed to get review threads for PR #{pr_number}: {e}")
            return []

    def get_pr_review_threads_strict(self, repo_name: str, pr_number: int) -> List[ReviewThread]:
        """Get review threads while preserving lookup failures for merge gates."""
        return self._get_pr_review_threads(repo_name, pr_number)

    def get_authenticated_user_login(self) -> str:
        """Return the login proven by this client's GitHub credential.

        Marker-based safety state may only trust comments authored through the
        same credential Auto-Coder uses to write those markers.  Keep this a
        strict lookup: an absent or malformed identity must not widen the set
        of trusted comment authors.
        """
        if self._auth_provider is not None:
            if self._auth_repository is None:
                raise RuntimeError("Controller repository is unavailable")
            return self._auth_provider.identity_for(self._auth_repository).login
        api = get_ghapi_client(self.token)
        user = api.users.get_authenticated()
        login = user.get("login") if isinstance(user, dict) else getattr(user, "login", None)
        if not isinstance(login, str) or not login:
            raise RuntimeError("GitHub did not return the authenticated user's login")
        return login

    def get_authenticated_controller_identity(self, repo_name: str | None = None) -> "ControllerIdentity":
        """Return the positive account ID and canonical login proven by this token."""
        if self._auth_provider is not None:
            target = repo_name or self._auth_repository
            if target is None:
                raise RuntimeError("Controller repository is unavailable")
            return self._auth_provider.identity_for(target)
        return self._controller_identity_for_token(self.token, repo_name)

    def _controller_identity_for_token(self, token: str, repo_name: str | None = None) -> "ControllerIdentity":
        """Prove a selected credential without selecting it again during the read."""
        from ..github_controller_auth import ControllerIdentity

        if not isinstance(token, str) or not token:
            raise RuntimeError("The active controller credential is unavailable")
        token_key = hashlib.sha256(token.encode()).hexdigest()
        cached = self._controller_identity_cache.get(token_key)
        if cached is not None:
            return cached
        api = get_ghapi_client(token)
        user = api("/user", verb="GET", headers={"Cache-Control": "no-cache"})
        login = user.get("login") if isinstance(user, dict) else getattr(user, "login", None)
        account_id = user.get("id") if isinstance(user, dict) else getattr(user, "id", None)
        if not isinstance(login, str) or not login or not isinstance(account_id, int) or isinstance(account_id, bool) or account_id <= 0:
            raise RuntimeError("GitHub did not return the authenticated account identity")
        identity = ControllerIdentity(login, account_id=account_id)
        self._controller_identity_cache[token_key] = identity
        return identity

    def resolve_github_account_identity(self, login: str) -> "ControllerIdentity":
        """Resolve a configured login through GitHub without inferring controller role."""
        return self._account_identity_for_token(self.token, login)

    def _account_identity_for_token(self, token: str, login: str) -> "ControllerIdentity":
        """Resolve historical account evidence under one selected credential."""
        from urllib.parse import quote

        from ..github_controller_auth import ControllerIdentity

        if not isinstance(login, str) or not login.strip():
            raise ValueError("A GitHub account login is required")
        api = get_ghapi_client(token)
        user = api(f"/users/{quote(login.strip(), safe='')}", verb="GET", headers={"Cache-Control": "no-cache"})
        canonical = user.get("login") if isinstance(user, dict) else getattr(user, "login", None)
        account_id = user.get("id") if isinstance(user, dict) else getattr(user, "id", None)
        if not isinstance(canonical, str) or not canonical or not isinstance(account_id, int) or isinstance(account_id, bool) or account_id <= 0:
            raise RuntimeError("GitHub account identity response was malformed")
        return ControllerIdentity(canonical, account_id=account_id)

    @contextmanager
    def controller_authority_scope(self, repo_name: str, author_set: "ControllerAuthorSet") -> Iterator[None]:
        """Pin operational authority and bind each native send to its checked token.

        The request may have been assembled before a token refresh. At the wire
        boundary, prove the currently selected token, compare the pinned author
        association, and bind that exact token to the request. Nothing reselects
        credentials after the check. Dedicated reviewer-App traffic is separate.
        """
        from ..controller_identity_history import ControllerHistoryCache, ControllerIdentityHistoryError, controller_author_set_for_client

        prepared: _ControllerCredentialSnapshot | None = None

        def relevant(context: GitHubRequestContext) -> bool:
            return context.subsystem in ("ghapi", "controller-strict")

        def prepare_authority(request: httpx.Request, context: GitHubRequestContext) -> None:
            nonlocal prepared
            if not relevant(context):
                return
            cache = getattr(self, "_controller_history_cache", None)
            if not isinstance(cache, ControllerHistoryCache):
                cache = ControllerHistoryCache()
                self._controller_history_cache = cache
            if self._auth_provider is not None:
                path = request.url.path
                permissions = {"issues": "write"} if "/issues/" in path else {"pull_requests": "write"}
                credential = self._credential_for(repo_name, permissions)
                selected_token = credential.token
                proven_identity = self._auth_provider.identity_for(repo_name)
            else:
                selected_token = self.token
                proven_identity = None
            current = controller_author_set_for_client(
                _ControllerCredentialSnapshot(self, selected_token, cache, proven_identity),
                repo_name,
            )
            if current.fingerprint != author_set.fingerprint:
                raise ControllerIdentityHistoryError("Controller identity or history changed before dispatch")
            if self._auth_provider is None and self.token != selected_token:
                raise ControllerIdentityHistoryError("Controller credential selection changed during authority proof")
            # A private successful-resolution copy makes final revalidation
            # local-only, without taking a peer's lock while holding admission.
            with cache.lock:
                local_cache = ControllerHistoryCache(cache.declaration_key, cache.prior)
            prepared = _ControllerCredentialSnapshot(self, selected_token, local_cache, current.current, True)

        def bind_authority(request: httpx.Request, context: GitHubRequestContext) -> None:
            if not relevant(context):
                return
            if context.api_origin != author_set.api_origin or (context.repository is not None and context.repository.casefold() != repo_name.casefold()):
                raise ControllerIdentityHistoryError("Controller operation target changed before dispatch")
            if prepared is None:
                raise ControllerIdentityHistoryError("Controller operation credential proof is unavailable")
            if self._auth_provider is None and self.token != prepared.token:
                raise GitHubMutationAuthorityRetry("Controller credential changed while waiting for dispatch")
            current = controller_author_set_for_client(prepared, repo_name)
            if current.fingerprint != author_set.fingerprint:
                raise ControllerIdentityHistoryError("Controller identity or history changed before dispatch")
            if self._auth_provider is None and self.token != prepared.token:
                raise GitHubMutationAuthorityRetry("Controller credential changed during dispatch validation")
            request.headers["Authorization"] = f"Bearer {prepared.token}"

        with guard_github_mutations(prepare_authority, bind_authority):
            yield

    def _get_pr_review_threads(self, repo_name: str, pr_number: int) -> List[ReviewThread]:
        """Fetch all review-thread pages and let callers decide error handling."""
        owner, repo = repo_name.split("/")
        query = """
            query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
              repository(owner: $owner, name: $name) {
                pullRequest(number: $number) {
                  reviewThreads(first: 100, after: $cursor) {
                    pageInfo {
                      hasNextPage
                      endCursor
                    }
                    nodes {
                      id
                      isResolved
                      isOutdated
                      comments(first: 100) {
                        pageInfo {
                          hasNextPage
                          endCursor
                        }
                        nodes {
                          databaseId
                          body
                          createdAt
                          updatedAt
                          replyTo { databaseId }
                          author {
                            __typename
                            login
                            ... on Bot {
                              databaseId
                            }
                            ... on EnterpriseUserAccount {
                              user {
                                databaseId
                              }
                            }
                            ... on Mannequin {
                              databaseId
                            }
                            ... on Organization {
                              databaseId
                            }
                            ... on User {
                              databaseId
                            }
                          }
                        }
                      }
                    }
                  }
                }
              }
            }
        """

        threads: List[ReviewThread] = []
        cursor: Optional[str] = None

        while True:
            variables: Dict[str, Any] = {"owner": owner, "name": repo, "number": pr_number, "cursor": cursor}
            response = self.graphql_query(query, variables)

            if not response or "data" not in response:
                raise RuntimeError(f"Review-thread response for PR #{pr_number} did not contain data")

            pr_data = response.get("data", {}).get("repository", {}).get("pullRequest")
            if not pr_data:
                raise RuntimeError(f"Review-thread response for PR #{pr_number} did not contain the pull request")

            review_threads_data = pr_data.get("reviewThreads")
            if review_threads_data is None:
                raise RuntimeError(f"Review-thread response for PR #{pr_number} did not contain reviewThreads")

            nodes = review_threads_data.get("nodes") or []
            for node in nodes:
                if node:
                    thread_id = node.get("id")
                    is_resolved = node.get("isResolved")
                    if not isinstance(thread_id, str) or not thread_id:
                        raise RuntimeError(f"Review-thread response for PR #{pr_number} contained a thread without a valid ID")
                    if not isinstance(is_resolved, bool):
                        raise RuntimeError(f"Review-thread response for PR #{pr_number} contained thread {thread_id} without an explicit resolved state")
                    comments_data = node.get("comments") or {}
                    comment_nodes = comments_data.get("nodes") or []
                    comments: List[ReviewThreadComment] = []
                    for comment_node in comment_nodes:
                        if not comment_node:
                            continue
                        author = comment_node.get("author") or {}
                        raw_author_id = author.get("databaseId")
                        if raw_author_id is None:
                            raw_author_id = (author.get("user") or {}).get("databaseId")
                        author_id = raw_author_id if isinstance(raw_author_id, int) and not isinstance(raw_author_id, bool) and raw_author_id > 0 else None
                        comments.append(
                            ReviewThreadComment(
                                database_id=comment_node.get("databaseId"),
                                body=str(comment_node.get("body", "") or ""),
                                author_login=str(author.get("login") or ""),
                                author_id=author_id,
                                author_type=str(author.get("__typename") or ""),
                                created_at=str(comment_node.get("createdAt") or ""),
                                updated_at=str(comment_node.get("updatedAt") or ""),
                                in_reply_to_id=(comment_node.get("replyTo") or {}).get("databaseId"),
                            )
                        )
                    comments_page = comments_data.get("pageInfo") or {}
                    comments_truncated = bool(comments_page.get("hasNextPage"))
                    comment_cursor = comments_page.get("endCursor")
                    while comments_truncated:
                        if not comment_cursor:
                            raise RuntimeError(f"Review thread {thread_id} omitted the next comment-page cursor")
                        comment_response = self.graphql_query(
                            """
                            query($thread: ID!, $cursor: String!) {
                              node(id: $thread) {
                                ... on PullRequestReviewThread {
                                  comments(first: 100, after: $cursor) {
                                    pageInfo { hasNextPage endCursor }
                                    nodes {
                                      databaseId body createdAt updatedAt
                                      replyTo { databaseId }
                                      author {
                                        __typename login
                                        ... on Bot { databaseId }
                                        ... on EnterpriseUserAccount { user { databaseId } }
                                        ... on Mannequin { databaseId }
                                        ... on Organization { databaseId }
                                        ... on User { databaseId }
                                      }
                                    }
                                  }
                                }
                              }
                            }
                            """,
                            {"thread": thread_id, "cursor": comment_cursor},
                        )
                        more = (((comment_response or {}).get("data") or {}).get("node") or {}).get("comments")
                        if not isinstance(more, dict):
                            raise RuntimeError(f"Review thread {thread_id} comment pagination was incomplete")
                        for comment_node in more.get("nodes") or []:
                            if not comment_node:
                                continue
                            author = comment_node.get("author") or {}
                            raw_author_id = author.get("databaseId")
                            if raw_author_id is None:
                                raw_author_id = (author.get("user") or {}).get("databaseId")
                            author_id = raw_author_id if isinstance(raw_author_id, int) and not isinstance(raw_author_id, bool) and raw_author_id > 0 else None
                            comments.append(
                                ReviewThreadComment(
                                    database_id=comment_node.get("databaseId"),
                                    body=str(comment_node.get("body") or ""),
                                    author_login=str(author.get("login") or ""),
                                    author_id=author_id,
                                    author_type=str(author.get("__typename") or ""),
                                    created_at=str(comment_node.get("createdAt") or ""),
                                    updated_at=str(comment_node.get("updatedAt") or ""),
                                    in_reply_to_id=(comment_node.get("replyTo") or {}).get("databaseId"),
                                )
                            )
                        more_page = more.get("pageInfo") or {}
                        comments_truncated = bool(more_page.get("hasNextPage"))
                        comment_cursor = more_page.get("endCursor")
                    threads.append(
                        ReviewThread(
                            id=thread_id,
                            is_resolved=is_resolved,
                            is_outdated=bool(node.get("isOutdated", False)),
                            comments=comments,
                            comments_truncated=comments_truncated,
                        )
                    )

            page_info = review_threads_data.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
            if not cursor:
                raise RuntimeError(f"Review-thread response for PR #{pr_number} omitted the next-page cursor")

        return threads

    def has_unresolved_review_threads(self, repo_name: str, pr_number: int) -> bool:
        """Check if a pull request has any unresolved review threads.

        Args:
            repo_name: Repository name (owner/repo)
            pr_number: Pull request number

        Returns:
            True if at least one review thread is unresolved, False otherwise.
        """
        threads = self.get_pr_review_threads(repo_name, pr_number)
        if not threads:
            return False
        return any(not thread.is_resolved for thread in threads)

    def reply_to_review_thread(self, repo_name: str, pr_number: int, root_comment_database_id: int, body: str) -> None:
        """Post a reply into an existing PR review-comment thread.

        Raises on any failure so a caller cannot mistake a failed post for a
        recorded explanation (fail-closed for automatic thread resolution).
        """
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"pull_requests": "write"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)
        api.pulls.create_reply_for_review_comment(owner, repo, pr_number, root_comment_database_id, body=body)

    def update_review_thread_comment(self, repo_name: str, comment_database_id: int, body: str) -> None:
        """Update one observed review reply and require exact mutation confirmation."""
        if not isinstance(comment_database_id, int) or isinstance(comment_database_id, bool) or comment_database_id <= 0:
            raise ValueError("A positive observed review-comment identity is required")
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"pull_requests": "write"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)
        response = api.pulls.update_review_comment(owner, repo, comment_database_id, body=body)
        if not isinstance(response, dict) or not isinstance(response.get("id"), int) or isinstance(response.get("id"), bool) or response.get("id") != comment_database_id or response.get("body") != body:
            raise RuntimeError(f"GitHub did not confirm the exact update of review comment {comment_database_id}")

    def resolve_review_thread(self, thread_id: str, *, repo_name: str | None = None) -> None:
        """Resolve a GitHub PR review thread via the ``resolveReviewThread`` mutation.

        Raises on any failure, including a response that does not confirm
        ``isResolved``, so a caller cannot treat an unresolved thread as
        resolved (fail-closed for automatic thread resolution).
        """
        mutation = _RESOLVE_REVIEW_THREAD_MUTATION
        from ..github_controller_auth import ControllerAuthError

        try:
            # GitHub requires Contents write for this mutation even though
            # neighboring review-comment writes only need Pull requests write.
            response = self.graphql_query(
                mutation,
                {"threadId": thread_id},
                repo_name=repo_name or self._auth_repository,
                required_permissions={"pull_requests": "write", "contents": "write"},
                definitive_resolve=True,
            )
        except ControllerAuthError as exc:
            raise RuntimeError(f"Could not obtain resolveReviewThread credential requiring pull_requests:write and contents:write from the existing repository-bound Controller provider ({exc.stage}/{exc.category})") from None
        thread = (((response or {}).get("data") or {}).get("resolveReviewThread") or {}).get("thread") or {}
        if thread.get("id") != thread_id or thread.get("isResolved") is not True:
            raise RuntimeError(f"GitHub did not confirm review thread {thread_id} as resolved")

    def unresolve_review_thread(self, thread_id: str, *, repo_name: str | None = None, stale_rollback: bool = False) -> None:
        """Revert a GitHub PR review thread to unresolved via ``unresolveReviewThread``.

        Used to undo a resolution performed against a PR head that turned out
        to be stale by the time the mutation completed. Raises on any failure,
        including a response that does not confirm the thread is no longer
        resolved, so a caller cannot mistake a failed revert for success.

        Only stale rollback owners opt in to typed refusal/uncertainty handling;
        they must durably retain the outcome and reconcile before retrying.
        Ordinary reopen callers retain the existing GraphQL retry/error contract.
        """
        mutation = _UNRESOLVE_REVIEW_THREAD_MUTATION
        response = self.graphql_query(
            mutation,
            {"threadId": thread_id},
            repo_name=repo_name or self._auth_repository,
            required_permissions={"pull_requests": "write"},
            **({"stale_rollback": True} if stale_rollback else {}),
        )
        thread = (((response or {}).get("data") or {}).get("unresolveReviewThread") or {}).get("thread") or {}
        # Fail closed on an ambiguous confirmation: a missing/empty payload or
        # a payload missing "isResolved" must not be mistaken for success just
        # because it happens to be falsy. Only an explicit match on this exact
        # thread ID with isResolved literally False counts as confirmed.
        if thread.get("id") != thread_id or thread.get("isResolved") is not False:
            raise RuntimeError(f"GitHub did not confirm review thread {thread_id} as unresolved")

    def has_linked_pr(self, repo_name: str, issue_number: int) -> bool:
        """Return whether this Issue currently has an open, natively connected PR.

        Only ``get_connected_prs``'s repository-qualified native connection
        evidence (a manual Development link or a recognized PR-body closing
        association) is consulted. An ordinary title/body mention is never
        connection evidence. Because a ``False`` result here authorizes
        lifecycle mutation (stale-session replacement), the connection lookup
        is strict: an unreadable or ambiguous response raises instead of being
        reported as "no linked PR", and callers must defer the affected
        lifecycle action rather than treat the exception as a found or
        missing PR.
        """
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"pull_requests": "read"}) if self._auth_provider is not None else get_ghapi_client(self.token)
        linked_prs = self.get_connected_prs(repo_name, issue_number, strict=True)
        for pr_num in linked_prs:
            pr_data = api.pulls.get(owner, repo, pr_num)
            if pr_data.get("state") == "open":
                return True
        return False

    def find_closing_pr(self, repo_name: str, issue_number: int) -> Optional[int]:
        """Find a PR that closes the given issue.

        Updated to use REST Timeline.
        """
        try:
            owner, repo = repo_name.split("/")
            api = get_ghapi_client(self.token)

            # Check timeline for 'connected' events (strongest link)
            timeline = self._get_issue_timeline(repo_name, issue_number)
            for event in timeline:
                if event.get("event") == "connected":
                    source = event.get("source", {})
                    if "issue" in source and "pull_request" in source["issue"]:
                        pr_num = source["issue"]["number"]
                        # Check if open
                        try:
                            # Use api.pulls.get
                            pr_data = api.pulls.get(owner, repo, pr_num)
                            if pr_data.get("state") == "open":
                                logger.info(f"Found closing PR #{pr_num} via timeline 'connected' event")
                                return pr_num
                        except:
                            continue

            # Fallback: Search for PRs that reference this issue in title/body
            # Use already migrated get_open_pull_requests
            try:
                prs = self.get_open_pull_requests(repo_name)
            except Exception:
                prs = []

            issue_ref_patterns = [
                f"fixes #{issue_number}",
                f"fix issue #{issue_number}",
                f"close #{issue_number}",
                f"closes #{issue_number}",
                f"resolves #{issue_number}",
                f"#{issue_number}",  # Direct issue reference in title
                f"issue #{issue_number}",  # Issue reference in body
            ]

            for pr in prs:
                title = pr.get("title", "")
                body = pr.get("body", "") or ""
                pr_text = f"{title} {body}".lower()

                if any(pattern.lower() in pr_text for pattern in issue_ref_patterns):
                    logger.info(f"Found closing PR #{pr.number} for issue #{issue_number} via text search")
                    return pr.number

            logger.debug(f"No closing PR found for issue #{issue_number}")
            return None

        except GithubException as e:
            logger.error(f"Failed to find closing PR for issue #{issue_number}: {e}")
            return None

    def verify_pr_closes_issue(self, repo_name: str, pr_number: int, issue_number: int) -> bool:
        """Verify if a PR is linked to close an issue via REST Timeline.

        Replaces usage of get_pr_closing_issues for validation.
        """
        try:
            timeline = self._get_issue_timeline(repo_name, issue_number)
            # Check for 'connected' event from this PR
            for event in timeline:
                if event.get("event") == "connected":
                    source = event.get("source", {})
                    if "issue" in source and source["issue"].get("number") == pr_number:
                        return True

            # If not found in connected, it might be just text referenced but not yet 'connected'
            # (GitHub sometimes delays connecting, or if it's not a mergeable branch yet?)
            # But the caller usually wants to check if we SET IT UP correctly.
            # If we just created the PR, the event might not exist yet?
            # Actually, the user code waits 2 seconds.

            return False
        except Exception as e:
            logger.warning(f"Failed to verify PR closing link: {e}")
            return False

    # Deprecated/Removed: get_pr_closing_issues

    @retry_with_backoff()
    def get_parent_issue_details(self, repo_name: str, issue_number: int) -> Optional[Dict[str, Any]]:
        """Get details of the parent issue if it exists using GitHub REST API.

        This uses the REST API with the sub-issues preview header.
        """
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "read"})

            # Fetch parent issue using dedicated endpoint via GhApi
            # Endpoint: GET /repos/{owner}/{repo}/issues/{issue_number}/parent
            # Note: We use GhApi generic call string method because 'get_parent_issue' might not be in the installed spec.

            try:
                # Use raw path call with GhApi
                parent_issue = api(f"/repos/{owner}/{repo}/issues/{issue_number}/parent", verb="GET", headers={"X-GitHub-Api-Version": "2022-11-28", "Accept": "application/vnd.github+json"})
                if parent_issue:
                    # Check if response is wrapped in 'parent' key
                    if not parent_issue.get("number") and parent_issue.get("parent"):
                        parent_issue = parent_issue.get("parent")

                    if parent_issue.get("number"):
                        # Use .get() method to be safe if parent_issue is a dict or AttrDict
                        logger.info(f"Issue #{issue_number} has parent issue #{parent_issue.get('number')}: {parent_issue.get('title')}")
                        return parent_issue

                    if parent_issue.get("status") == "404":
                        logger.warning(f"Dedicated parent endpoint returned 404 for issue #{issue_number}. Attempting fallback.")
                    else:
                        logger.warning(f"Parent issue response missing number: {parent_issue}")

            except Exception as e:
                # Log but continue to fallback
                logger.warning(f"Dedicated parent endpoint failed: {e}")

            # Fallback: check Parent-Issue metadata in the issue body
            try:
                issue_obj = self.get_issue(repo_name, issue_number)
                if issue_obj:
                    body = getattr(issue_obj, "body", None) or (issue_obj.get("body") if isinstance(issue_obj, dict) else "") or ""
                    fallback_parent_number = parse_parent_issue_number(body, current_issue_number=issue_number)
                    if fallback_parent_number is not None and fallback_parent_number != issue_number:
                        # Attempt conversion to native sub-issue
                        sub_issue_id = getattr(issue_obj, "id", None) or (issue_obj.get("id") if isinstance(issue_obj, dict) else None)
                        self.add_sub_issue(repo_name, fallback_parent_number, issue_number, sub_issue_id=sub_issue_id)

                        # Retrieve parent issue details
                        parent_obj = self.get_issue(repo_name, fallback_parent_number)
                        if parent_obj:
                            parent_data = dict(parent_obj) if hasattr(parent_obj, "__iter__") and not isinstance(parent_obj, (str, bytes)) and isinstance(parent_obj, dict) else {}
                            if not parent_data:
                                parent_data = {
                                    "number": getattr(parent_obj, "number", fallback_parent_number),
                                    "title": getattr(parent_obj, "title", ""),
                                    "state": getattr(parent_obj, "state", ""),
                                    "body": getattr(parent_obj, "body", "") or "",
                                }
                            logger.info(f"Issue #{issue_number} has fallback parent issue #{fallback_parent_number}")
                            return parent_data
            except Exception as e:
                logger.warning(f"Fallback parent issue check failed for #{issue_number}: {e}")

        except Exception as e:
            # 404 is common for issues without parents if the endpoint returns 404.
            if "404" in str(e):
                return None
            logger.error(f"Failed to get parent issue for issue #{issue_number}: {e}")
            return None

        return None

    def get_parent_issue_body(self, repo_name: str, issue_number: int) -> Optional[str]:
        """Get parent issue body content for a given issue using REST API.

        Args:
            repo_name: Repository name in format 'owner/repo'
            issue_number: Issue number to check for parent issue

        Returns:
            Parent issue body as a string if exists, None otherwise.
        """
        try:
            # First get parent issue details to check if parent exists
            parent_details = self.get_parent_issue_details(repo_name, issue_number)
            if not parent_details:
                logger.debug(f"Issue #{issue_number} has no parent issue")
                return None

            parent_number = parent_details.get("number")
            if not parent_number:
                logger.debug(f"Issue #{issue_number} parent has no number")
                return None

            logger.debug(f"Fetching body for parent issue #{parent_number} of issue #{issue_number}")

            # Use standard REST get_issue which is already migrated/available
            parent_issue = self.get_issue(repo_name, parent_number)
            if parent_issue:
                # parent_issue might be object or dict depending on get_issue impl (AttrDict usually)
                body = getattr(parent_issue, "body", None) or parent_issue.get("body")
                if body:
                    logger.info(f"Retrieved body for parent issue #{parent_number} ({len(body) if body else 0} chars)")
                    return body

            logger.debug(f"No body found for parent issue #{parent_number}")
            return None

        except Exception as e:
            logger.error(f"Failed to get parent issue body for issue #{issue_number}: {e}")
            return None

    def create_issue(self, repo_name: str, title: str, body: str, labels: Optional[List[str]] = None) -> Any:
        """Create a new issue in the repository.

        Returns:
            GhApi issue object (AttrDict).
        """
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})

            # api.issues.create(owner, repo, title, body=None, ... labels=None)
            issue = api.issues.create(owner, repo, title=title, body=body, labels=labels or [])

            logger.info(f"Created issue #{issue.number}: {title}")

            # Invalidate cache
            with self._open_issues_cache_lock:
                self._open_issues_cache = None

            return issue

        except Exception as e:
            logger.error(f"Failed to create issue in {repo_name}: {e}")
            raise

    def add_comment_to_issue(self, repo_name: str, issue_number: int, comment: str) -> None:
        """Add a comment to an existing issue."""
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})

            api.issues.create_comment(owner, repo, issue_number, body=comment)
            logger.debug(f"Added comment to issue #{issue_number}")

        except Exception as e:
            logger.error(f"Failed to add comment to issue #{issue_number}: {e}")
            raise

    def publish_issue_review_comment(self, repo_name: str, issue_number: int, body: str, authorize_fn: Callable[[], bool]) -> "PublicationReceipt":
        """Publish an Issue validation findings comment via the dedicated reviewer App.

        Deliberately never uses ``self.token`` (Issue #2026, REQ-002): Issue
        specification/decomposition validation findings must be authored by
        the dedicated reviewer App identity, never the ordinary controller
        credential this class otherwise uses for label/edit/close mutations.
        """
        from ..issue_review_publication import publish_findings_comment

        return publish_findings_comment(repo_name, issue_number, body, authorize_fn)

    def reviewer_app_identity(self, repo_name: str) -> "ReviewerAppIdentity":
        """Resolve the dedicated reviewer App's own bot identity for authorship checks.

        Kept behind this duck-typed method (rather than a free function
        called directly from validation-lifecycle code) so every reviewer-App
        interaction goes through the same ``github``-shaped boundary as
        comments/labels/snapshots.
        """
        from ..github_app_reviewer import resolve_reviewer_app_identity

        return resolve_reviewer_app_identity(repo_name)

    def close_issue(self, repo_name: str, issue_number: int, comment: Optional[str] = None) -> None:
        """Close an issue with optional comment."""
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})

            if comment:
                api.issues.create_comment(owner, repo, issue_number, body=comment)

            with self._issue_read_mutation(repo_name):
                api.issues.update(owner, repo, issue_number, state="closed")
            logger.info(f"Closed issue #{issue_number}")

            # Update cache
            self._update_cached_issue(repo_name, issue_number, state="closed")

        except Exception as e:
            logger.error(f"Failed to close issue #{issue_number}: {e}")
            raise

    def reopen_issue(self, repo_name: str, issue_number: int, comment: Optional[str] = None) -> None:
        """Reopen a closed issue with optional comment."""
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})

            if comment:
                api.issues.create_comment(owner, repo, issue_number, body=comment)

            with self._issue_read_mutation(repo_name):
                api.issues.update(owner, repo, issue_number, state="open")
            logger.info(f"Reopened issue #{issue_number}")

            # Invalidate cache
            with self._open_issues_cache_lock:
                self._open_issues_cache = None

        except Exception as e:
            logger.error(f"Failed to reopen issue #{issue_number}: {e}")

    def create_commit_status(
        self,
        repo_name: str,
        sha: str,
        state: str,
        target_url: str = "",
        description: str = "",
        context: str = "default",
    ) -> None:
        """Create a commit status.

        Args:
            repo_name: Repository name in format 'owner/repo'
            sha: Commit SHA
            state: Status state (pending, success, error, failure)
            target_url: URL to link to
            description: Description of the status
            context: Context label for the status
        """
        try:
            owner, repo = repo_name.split("/")
            api = get_ghapi_client(self.token)

            # api.repos.create_commit_status(owner, repo, sha, state, target_url, description, context)
            api.repos.create_commit_status(owner, repo, sha, state=state, target_url=target_url, description=description, context=context)
            logger.info(f"Created commit status '{state}' for {sha[:8]} (context: {context})")

        except Exception as e:
            logger.error(f"Failed to create commit status for {sha[:8]}: {e}")
            raise

    def close_pr(self, repo_name: str, pr_number: int, comment: Optional[str] = None) -> None:
        """Close a pull request with optional comment."""
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"pull_requests": "write", "issues": "write"})

            if comment:
                # PRs are issues for comments
                api.issues.create_comment(owner, repo, pr_number, body=comment)

            api.pulls.update(owner, repo, pr_number, state="closed")
            logger.info(f"Closed PR #{pr_number}")

        except Exception as e:
            logger.error(f"Failed to close PR #{pr_number}: {e}")
            raise

    def add_comment_to_pr(self, repo_name: str, pr_number: int, comment: str) -> None:
        """Add a comment to a pull request."""
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})

            # PRs are issues for comments
            api.issues.create_comment(owner, repo, pr_number, body=comment)
            logger.info(f"Added comment to PR #{pr_number}")

        except Exception as e:
            logger.error(f"Failed to add comment to PR #{pr_number}: {e}")
            raise

    def get_pr_comments(self, repo_name: str, pr_number: int) -> List[Dict[str, Any]]:
        """Get all comments for a pull request.

        Fetches issue comments (conversation), not code review comments.
        """
        return self.get_issue_comments(repo_name, pr_number)

    def get_pr_comments_strict(self, repo_name: str, pr_number: int) -> List[Dict[str, Any]]:
        """Read every native conversation page without cached or partial results."""
        owner, repo = repo_name.split("/")
        url = f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_number}/comments"
        result: list[dict] = []
        observed_ids: set[int] = set()
        for page in range(1, COMMENTS_MAX_PAGES + 1):
            credential = self._credential_for(repo_name, {"issues": "read"})
            headers = {"Authorization": f"Bearer {credential.token}", "Accept": "application/vnd.github+json", "Cache-Control": "no-cache"}
            response = _strict_request("GET", url, headers=headers, params={"per_page": 100, "page": page}, follow_redirects=False, timeout=30)
            response.raise_for_status()
            try:
                comments = response.json()
            except (ValueError, UnicodeDecodeError) as exc:
                raise RuntimeError("Native PR conversation response was not valid JSON") from exc
            if not isinstance(comments, list) or len(comments) > 100:
                raise RuntimeError("Native PR conversation page is malformed")
            for comment in comments:
                if not isinstance(comment, dict):
                    raise RuntimeError("Native PR conversation contains a malformed comment")
                comment_id, body, user = comment.get("id"), comment.get("body"), comment.get("user")
                if type(comment_id) is not int or comment_id <= 0 or not isinstance(body, str) or comment_id in observed_ids:
                    raise RuntimeError("Native PR conversation comment identity/body is invalid or repeated")
                if user is not None and (not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0 or not isinstance(user.get("login"), str) or not user["login"].strip()):
                    raise RuntimeError("Native PR conversation author identity is malformed")
                observed_ids.add(comment_id)
                result.append({"id": comment_id, "body": body, "created_at": comment.get("created_at"), "user": {"login": user["login"], "id": user["id"]} if user is not None else None})
            next_url = response.links.get("next", {}).get("url")
            if next_url is not None:
                try:
                    target, expected = httpx.URL(next_url), httpx.URL(url)
                    valid_next = (target.scheme, target.host, target.port, target.path) == (expected.scheme, expected.host, expected.port, expected.path) and not target.userinfo and not target.fragment and target.params.get("page") == str(page + 1) and target.params.get("per_page") == "100"
                except (TypeError, ValueError, httpx.InvalidURL):
                    valid_next = False
                if not valid_next or not comments:
                    raise RuntimeError("Native PR conversation pagination is incomplete or invalid")
            elif len(comments) < 100:
                return result
        raise RuntimeError(f"Native PR conversation is incomplete after {COMMENTS_MAX_PAGES} pages")

    def get_issue_comments_strict(self, repo_name: str, issue_number: int) -> List[Dict[str, Any]]:
        """Get Issue comments freshly while preserving REST lookup failures."""
        return self._get_issue_comments(repo_name, issue_number, fresh=True)

    def get_issue_comments(self, repo_name: str, issue_number: int) -> List[Dict[str, Any]]:
        """Get all comments for an issue (or PR conversation).

        Every page is fetched: the REST API returns at most `per_page` comments per
        request, so a single call would silently truncate long conversations and make
        callers (e.g. attempt tracking) read a stale state.
        """
        try:
            return self._get_issue_comments(repo_name, issue_number)
        except Exception as e:
            logger.error(f"Failed to get comments for issue/PR #{issue_number}: {e}")
            return []

    def _get_issue_comments(self, repo_name: str, issue_number: int, fresh: bool = False) -> List[Dict[str, Any]]:
        """Fetch every comment page and let callers decide how to handle errors."""
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"issues": "read"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)

        per_page = 100
        result = []
        page = 1
        while page <= COMMENTS_MAX_PAGES:
            if fresh:
                comments = api(
                    f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
                    verb="GET",
                    headers={"Cache-Control": "no-cache"},
                    query={"per_page": per_page, "page": page},
                )
                if not isinstance(comments, list):
                    raise RuntimeError(f"Invalid Issue comment page {page} for {repo_name}#{issue_number}")
            else:
                comments = api.issues.list_comments(owner, repo, issue_number, per_page=per_page, page=page)
            if not comments:
                break

            for comment in comments:
                user = comment.get("user")
                created_at = comment.get("created_at")
                if hasattr(created_at, "isoformat"):
                    created_at = created_at.isoformat()

                entry = {"body": comment.get("body"), "created_at": created_at, "user": {"login": user.get("login"), "id": user.get("id")} if user else None, "id": comment.get("id")}
                if fresh:
                    # Check optional REST links before projecting away native fields.
                    # Returning a partial conversation would hide conflicting scope.
                    issue_url = f"https://api.github.com/repos/{repo_name}/issues/{issue_number}"
                    comment_url = f"https://api.github.com/repos/{repo_name}/issues/comments/{comment.get('id')}"
                    if str(comment.get("issue_url", issue_url)).casefold() != issue_url.casefold() or str(comment.get("url", comment_url)).casefold() != comment_url.casefold():
                        raise RuntimeError(f"Conflicting Issue comment scope on page {page} for {repo_name}#{issue_number}")
                    entry["html_url"] = comment.get("html_url")
                result.append(entry)

            if len(comments) < per_page:
                break
            page += 1
        else:
            message = f"Stopped fetching comments for issue/PR #{issue_number} after {COMMENTS_MAX_PAGES} pages"
            if fresh:
                raise RuntimeError(message)
            logger.warning(message)

        return result

    def update_comment_for_issue(self, repo_name: str, comment_id: int, body: str) -> None:
        """Update an existing comment."""
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})
            api.issues.update_comment(owner, repo, comment_id, body=body)
            logger.info(f"Updated comment {comment_id} in {repo_name}")
        except Exception as e:
            logger.error(f"Failed to update comment {comment_id} in {repo_name}: {e}")
            raise

    def get_pr_diff(self, repo_name: str, pr_number: int) -> str:
        """Get PR diff content (raw text)."""
        try:
            owner, repo = repo_name.split("/")
            # Use low-level client to get raw text, bypassing GhApi's json assumption
            client = get_caching_client()
            url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}"
            credential = self._credential_for(repo_name, {"pull_requests": "read"})
            headers = {"Authorization": f"bearer {credential.token}", "Accept": "application/vnd.github.v3.diff", "X-GitHub-Api-Version": "2022-11-28"}
            response = _caching_request(client, "GET", url, headers=headers, path_template=f"/repos/{owner}/{repo}/pulls/{{id}}")
            response.raise_for_status()
            return response.text
        except Exception as e:
            logger.error(f"Failed to get PR diff for #{pr_number}: {e}")
            raise

    @retry_with_backoff()
    def get_pr_changed_file_count(self, repo_name: str, pr_number: int) -> int:
        """Fetch the authoritative changed-file count independently of raw diff."""
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"pull_requests": "read"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)
        pr_data = api.pulls.get(owner, repo, pr_number)
        changed_files = pr_data.get("changed_files")
        if isinstance(changed_files, bool) or not isinstance(changed_files, int) or changed_files < 0:
            raise ValueError(f"PR #{pr_number} response did not contain a valid changed_files count")
        return changed_files

    def get_pr_changed_files(self, repo_name: str, pr_number: int) -> List[Dict[str, Any]]:
        """Return every REST changed-file record for a pull request.

        Each page is retried independently (rather than restarting the whole
        pagination loop) so a transient failure on a later page cannot discard
        records a prior page already retrieved. If a page's retries are
        exhausted, ``PartialPRChangedFilesError`` is raised carrying every
        record fetched so far, so a caller can still use that successfully
        retrieved per-path evidence instead of losing it alongside the
        failure.
        """
        owner, repo = repo_name.split("/")
        api = self.api_for(repo_name, required_permissions={"pull_requests": "read"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)
        return _paginate_pr_changed_files(pr_number, lambda page: api.pulls.list_files(owner, repo, pr_number, per_page=100, page=page))

    @retry_with_backoff()
    def get_pr_diff_strict(self, repo_name: str, pr_number: int) -> str:
        """Fetch the raw PR diff directly, bypassing every cache.

        Used only where the caller must reconfirm the exact live diff instead
        of a possibly-stale cached response (e.g. revalidating a snapshot
        before authorizing a verdict).
        """
        owner, repo = repo_name.split("/")
        credential = self._credential_for(repo_name, {"pull_requests": "read"})
        headers = {"Authorization": f"bearer {credential.token}", "Accept": "application/vnd.github.v3.diff", "X-GitHub-Api-Version": "2022-11-28"}
        response = _strict_request("GET", f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}", headers=headers, timeout=30)
        response.raise_for_status()
        return response.text

    @retry_with_backoff()
    def get_pr_changed_file_count_strict(self, repo_name: str, pr_number: int) -> int:
        """Fetch the authoritative changed-file count directly, bypassing every cache."""
        owner, repo = repo_name.split("/")
        credential = self._credential_for(repo_name, {"pull_requests": "read"})
        headers = {"Authorization": f"Bearer {credential.token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        response = _strict_request("GET", f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}", headers=headers, timeout=30)
        response.raise_for_status()
        payload = response.json()
        changed_files = payload.get("changed_files") if isinstance(payload, dict) else None
        if isinstance(changed_files, bool) or not isinstance(changed_files, int) or changed_files < 0:
            raise ValueError(f"PR #{pr_number} response did not contain a valid changed_files count")
        return changed_files

    def get_pr_changed_files_strict(self, repo_name: str, pr_number: int) -> List[Dict[str, Any]]:
        """Return every REST changed-file record directly, bypassing every cache.

        Mirrors ``get_pr_changed_files``'s per-page retry and partial-failure
        behavior so a revalidation snapshot cannot be authorized from a stale
        cached listing while still preserving any successfully fetched pages.
        """
        owner, repo = repo_name.split("/")

        def _fetch_page(page: int) -> Any:
            credential = self._credential_for(repo_name, {"pull_requests": "read"})
            headers = {"Authorization": f"Bearer {credential.token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            response = _strict_request("GET", f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}/files", headers=headers, params={"per_page": 100, "page": page}, timeout=30)
            response.raise_for_status()
            return response.json()

        return _paginate_pr_changed_files(pr_number, _fetch_page)

    def get_pr_commit_messages_strict(self, repo_name: str, pr_number: int, expected_head: str, expected_count: int) -> tuple[str, ...]:
        """Read complete immutable messages of the exact PR for merge-time closing directives."""
        if type(expected_count) is not int or not 1 <= expected_count <= 250 or not isinstance(expected_head, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", expected_head):
            raise ValueError("Expected a full product head and a natively enumerable PR commit count")
        history = self.get_pr_automation_history_strict(repo_name, pr_number, require_repository=True)
        if not history.complete or history.head_sha != expected_head or history.commit_count != expected_count:
            raise ValueError("The exact PR commit messages could not be confirmed")
        return tuple(commit.message for commit in history.commits)

    def get_pr_automation_history_strict(self, repo_name: str, pr_number: int, *, require_repository: bool = False):
        """Read stable, uncached PR history for the automation stop boundary.

        GitHub's PR commit endpoint exposes at most 250 commits. The total
        count remains authoritative above that limit, sufficient to stop an
        oversized PR, but an incomplete list never permits processing/resume.
        """
        from ..pr_automation_guard import PRCommit, PRCommitHistory, has_pending_pr_label

        def current_pr() -> Any:
            pr = self.get_pull_request_metadata_strict(repo_name, pr_number)
            if require_repository:
                native = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
                if not isinstance(native, str) or native.casefold() != repo_name.casefold():
                    raise ValueError("PR commit history belongs to a different or unavailable repository")
            return pr

        before = current_pr()
        head = (before.get("head") or {}).get("sha")
        count = before.get("commits")
        if not isinstance(head, str) or not head or type(count) is not int or count < 0:
            raise ValueError("PR head and commit count are unavailable")
        base = (before.get("base") or {}).get("sha")
        if not isinstance(base, str) or not base:
            raise ValueError("PR base identity is unavailable")
        key = (repo_name.casefold(), pr_number, head, count, base)
        cache = getattr(self, "_pr_automation_history_cache", None)
        if isinstance(cache, dict) and key in cache:
            # Commit identities are immutable at this key; labels can change at the same head.
            return PRCommitHistory(head, count, cache[key], pending=has_pending_pr_label(before.get("labels")))
        commits = []
        for page in range(1, 4):
            credential = self._credential_for(repo_name, {"pull_requests": "read"})
            headers = {"Authorization": f"Bearer {credential.token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            response = _strict_request("GET", f"https://api.github.com/repos/{repo_name}/pulls/{pr_number}/commits", headers=headers, params={"per_page": 100, "page": page}, timeout=30)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise ValueError("PR commit page is malformed")
            for item in payload:
                if not isinstance(item, dict) or not isinstance(item.get("sha"), str) or not isinstance(item.get("commit"), dict) or not isinstance(item["commit"].get("message"), str):
                    raise ValueError("PR commit identity or message is malformed")
                commits.append(PRCommit(item["sha"], item["commit"]["message"]))
            if len(payload) < 100:
                break
        after = current_pr()
        if ((after.get("head") or {}).get("sha"), after.get("commits"), (after.get("base") or {}).get("sha")) != (head, count, base):
            raise ValueError("PR history changed during observation")
        history = PRCommitHistory(head, count, tuple(commits), complete=len(commits) == count, pending=has_pending_pr_label(after.get("labels")))
        history.validate()
        if not history.complete and count <= 250:
            raise ValueError("PR commit history could not be completely enumerated")
        if history.complete:
            if not isinstance(cache, dict):
                cache = {}
                self._pr_automation_history_cache = cache
            if len(cache) >= 128:
                cache.pop(next(iter(cache)), None)
            cache[key] = history.commits
        return history

    def get_pr_commits(self, repo_name: str, pr_number: int) -> List[Dict[str, Any]]:
        """Get all commits for a pull request."""
        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"pull_requests": "read"}) if self._auth_provider is not None else get_ghapi_client(self.token)

            commits = api.pulls.list_commits(owner, repo, pr_number)

            result = []
            for c in commits:
                commit_info = c.get("commit", {})
                committer = commit_info.get("committer", {})
                date = committer.get("date")
                if hasattr(date, "isoformat"):
                    date = date.isoformat()

                result.append({"sha": c.get("sha"), "commit": {"message": commit_info.get("message"), "committer": {"date": date, "name": committer.get("name")}}, "author": {"login": c.get("author", {}).get("login")} if c.get("author") else None})
            return result
        except Exception as e:
            logger.error(f"Failed to get commits for PR #{pr_number}: {e}")
            return []

    def get_pr_reviews(self, repo_name: str, pr_number: int) -> List[Dict[str, Any]]:
        """Get all reviews for a pull request."""
        try:
            return self._get_pr_reviews(repo_name, pr_number)
        except Exception as e:
            logger.error(f"Failed to get reviews for PR #{pr_number}: {e}")
            return []

    def get_pr_reviews_strict(self, repo_name: str, pr_number: int, *, require_complete: bool = False) -> List[Dict[str, Any]]:
        """Get PR reviews while preserving REST lookup failures.

        Used for merge-critical persisted state lookups (e.g. adversarial
        validation) that must fail closed instead of treating an API error
        as "no reviews". ``require_complete`` also rejects a listing that
        reaches the pagination bound without an observed terminal page.
        """
        return self._get_pr_reviews(repo_name, pr_number, require_complete=require_complete)

    def get_pr_review_strict(self, repo_name: str, pr_number: int, review_id: int) -> dict:
        """Read one exact native publication, without cached or listing fallback."""
        credential = self._credential_for(repo_name, {"pull_requests": "read"})
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if credential.token:
            headers["Authorization"] = f"Bearer {credential.token}"
        response = _strict_request("GET", f"https://api.github.com/repos/{repo_name}/pulls/{pr_number}/reviews/{review_id}", headers=headers, follow_redirects=False, timeout=30)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("id") != review_id:
            raise RuntimeError("Native review identity is missing or changed")
        return payload

    def get_check_runs_for_ref_strict(self, repo_name: str, head_sha: str) -> List[Dict[str, Any]]:
        """Fetch every native check run for an exact head without cache fallback."""
        owner, repo = repo_name.split("/")
        credential = self._credential_for(repo_name, {"checks": "read"})
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if credential.token:
            headers["Authorization"] = f"Bearer {credential.token}"
        result: List[Dict[str, Any]] = []
        page = 1
        while True:
            response = _strict_request(
                "GET",
                f"https://api.github.com/repos/{owner}/{repo}/commits/{head_sha}/check-runs?per_page=100&page={page}",
                headers=headers,
                follow_redirects=False,
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            entries = payload.get("check_runs") if isinstance(payload, dict) else None
            if not isinstance(entries, list) or any(not isinstance(item, dict) or item.get("head_sha") != head_sha for item in entries):
                raise RuntimeError("GitHub returned malformed or mismatched native check state")
            result.extend(entries)
            if len(entries) < 100:
                return result
            page += 1

    def _get_pr_reviews(self, repo_name: str, pr_number: int, *, require_complete: bool = False) -> List[Dict[str, Any]]:
        owner, repo = repo_name.split("/")
        if require_complete:
            credential = self._credential_for(repo_name, {"pull_requests": "read"})
            headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            if credential.token:
                headers["Authorization"] = f"Bearer {credential.token}"
        else:
            api = self.api_for(repo_name, required_permissions={"pull_requests": "read"}) if getattr(self, "_auth_provider", None) is not None else get_ghapi_client(self.token)

        per_page = 100
        result: List[Dict[str, Any]] = []
        page = 1
        while page <= COMMENTS_MAX_PAGES:
            if require_complete:
                response = _strict_request("GET", f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}/reviews?per_page={per_page}&page={page}", headers=headers, follow_redirects=False, timeout=30)
                response.raise_for_status()
                reviews = response.json()
                if not isinstance(reviews, list) or any(not isinstance(review, dict) for review in reviews):
                    raise RuntimeError("GitHub returned malformed native review state")
            else:
                reviews = api.pulls.list_reviews(owner, repo, pr_number, per_page=per_page, page=page)
            if not reviews:
                break

            for r in reviews:
                submitted_at = r.get("submitted_at")
                if hasattr(submitted_at, "isoformat"):
                    submitted_at = submitted_at.isoformat()

                user = r.get("user")
                result.append(
                    {
                        "id": r.get("id"),
                        "commit_id": r.get("commit_id"),
                        "state": r.get("state"),
                        "body": r.get("body"),
                        "submitted_at": submitted_at,
                        "user": {"login": user.get("login")} if user else None,
                    }
                )

            if len(reviews) < per_page:
                break
            page += 1
        else:
            message = f"Stopped fetching reviews for PR #{pr_number} after {COMMENTS_MAX_PAGES} pages"
            if require_complete:
                raise RuntimeError(message)
            logger.warning(message)

        return result

    def get_open_sub_issues(self, repo_name: str, issue_number: int) -> List[int]:
        """Get list of open sub-issues using GitHub REST API.

        Uses the sub-issues endpoint: /repos/{owner}/{repo}/issues/{issue_number}/sub_issues
        """
        open_sub_issues = []

        # Check cache first
        cache_key = (repo_name, issue_number)
        if cache_key in self._sub_issue_cache:
            return self._sub_issue_cache[cache_key]

        # We need to check the state of each sub-issue.
        # The list_sub_issues endpoint might return state, checking...
        # If the endpoint returns issue objects, they have a 'state' field.
        # Assuming get_all_sub_issues now returns objects or we fetch them.
        # To keep get_all_sub_issues returning List[int] as per signature,
        # we might need to fetch details here, OR update get_all_sub_issues to return dicts?
        # The current contract says List[int].

        # Let's verify what the endpoint returns. Usually list of issues.
        # For efficiency, let's have a private method that returns the full data.

        try:
            sub_issues_data = self._fetch_sub_issues_data(repo_name, issue_number)
            open_sub_issues = [i["number"] for i in sub_issues_data if i.get("state") == "open" and i.get("number") != issue_number]

            # Merge fallback sub-issues from memory cache if present
            with self._open_issues_cache_lock:
                if self._open_issues_cache is not None and self._open_issues_cache_repo == repo_name:
                    for cached_issue in self._open_issues_cache:
                        if cached_issue.get("parent_issue_number") == issue_number and cached_issue.get("state") == "open":
                            c_num = cached_issue.get("number")
                            if isinstance(c_num, int) and c_num not in open_sub_issues and c_num != issue_number:
                                open_sub_issues.append(c_num)

            open_sub_issues.sort()

            # Update cache for open sub-issues (compatibility)
            cache_key = (repo_name, issue_number)
            self._sub_issue_cache[cache_key] = open_sub_issues

            return open_sub_issues
        except Exception as e:
            logger.error(f"Failed to get open sub-issues for #{issue_number}: {e}")
            return []

    @retry_with_backoff()
    def get_open_sub_issues_strict(self, repo_name: str, issue_number: int) -> List[int]:
        """Return current open children using valid HTTP cache entries without flattening failures."""
        children: list[int] = []
        for child in self._read_issue_resource(repo_name, issue_number, "sub_issues", paginated=True):
            if not isinstance(child, dict) or isinstance(child.get("number"), bool) or not isinstance(child.get("number"), int) or not isinstance(child.get("state"), str):
                raise RuntimeError("GitHub sub-issues response contained an invalid Issue")
            if child["state"].lower() == "open" and child["number"] != issue_number:
                children.append(child["number"])
        return sorted(set(children))

    @retry_with_backoff()
    def get_parent_issue_number_strict(self, repo_name: str, issue_number: int) -> Optional[int]:
        """Return the native parent identity using valid HTTP cache entries."""
        parent = self.get_parent_issue_details_strict(repo_name, issue_number)
        return parent["number"] if parent is not None else None

    def get_issue_hierarchy_generation_strict(self, repo_name: str, issue_number: int) -> str:
        """Return the cache-aware Issue revision guarding hierarchy reads."""
        snapshot = self.get_issue_dispatch_snapshot_strict(repo_name, issue_number)
        updated_at = snapshot.get("updated_at")
        if not isinstance(updated_at, str) or not updated_at:
            raise RuntimeError("GitHub Issue hierarchy generation was ambiguous")
        return updated_at

    def get_all_sub_issues(self, repo_name: str, issue_number: int) -> List[int]:
        """Get all sub-issues (open and closed) using GitHub REST API."""
        try:
            sub_issues_data = self._fetch_sub_issues_data(repo_name, issue_number)
            all_sub = [i["number"] for i in sub_issues_data if i.get("number") != issue_number]
            with self._open_issues_cache_lock:
                if self._open_issues_cache is not None and self._open_issues_cache_repo == repo_name:
                    for cached_issue in self._open_issues_cache:
                        if cached_issue.get("parent_issue_number") == issue_number:
                            c_num = cached_issue.get("number")
                            if isinstance(c_num, int) and c_num not in all_sub and c_num != issue_number:
                                all_sub.append(c_num)
            all_sub.sort()
            return all_sub
        except Exception as e:
            logger.error(f"Failed to get all sub-issues for issue #{issue_number}: {e}")
            return []

    def get_direct_sub_issues_strict(self, repo_name: str, issue_number: int, *, fresh: bool = False) -> List[Dict[str, Any]]:
        """Return complete direct-child membership using valid HTTP cache entries.

        Closed children are deliberately retained because execution state is not
        part of a submitted specification generation.
        """
        items = self._read_issue_resource(repo_name, issue_number, "sub_issues", paginated=True, fresh=fresh)
        for item in items:
            if not isinstance(item, dict) or isinstance(item.get("number"), bool) or not isinstance(item.get("number"), int):
                raise ValueError(f"GitHub returned an invalid direct child for {repo_name}#{issue_number}")
            if item["number"] == issue_number:
                raise ValueError(f"GitHub returned self-referential direct-child membership for {repo_name}#{issue_number}")
        return items

    def get_parent_issue_details_strict(self, repo_name: str, issue_number: int, *, fresh: bool = False) -> Optional[Dict[str, Any]]:
        """Return the native parent relationship using valid HTTP cache entries."""
        payload = self._read_issue_resource(repo_name, issue_number, "parent", absent_on_404=True, fresh=fresh)
        if payload is None:
            return None
        if isinstance(payload, dict) and isinstance(payload.get("parent"), dict):
            payload = payload["parent"]
        if not isinstance(payload, dict) or isinstance(payload.get("number"), bool) or not isinstance(payload.get("number"), int):
            raise ValueError(f"GitHub returned an ambiguous parent for {repo_name}#{issue_number}")
        return payload

    def _get_issue_dependencies_strict(self, repo_name: str, issue_number: int, relation: str, *, fresh: bool = False) -> List[Dict[str, Any]]:
        """Return one complete native Issue dependency relation through the HTTP cache."""
        if relation not in {"blocked_by", "blocking"}:
            raise ValueError("unsupported Issue dependency relation")
        items = self._read_issue_resource(repo_name, issue_number, f"dependencies/{relation}", paginated=True, fresh=fresh)
        for item in items:
            if not isinstance(item, dict) or isinstance(item.get("number"), bool) or not isinstance(item.get("number"), int) or isinstance(item.get("id"), bool) or not isinstance(item.get("id"), int):
                raise ValueError("GitHub returned a malformed Issue dependency")
        return items

    def get_blocked_by_strict(self, repo_name: str, issue_number: int, *, fresh: bool = False) -> List[Dict[str, Any]]:
        return self._get_issue_dependencies_strict(repo_name, issue_number, "blocked_by", fresh=fresh)

    def get_blocking_strict(self, repo_name: str, issue_number: int) -> List[Dict[str, Any]]:
        return self._get_issue_dependencies_strict(repo_name, issue_number, "blocking")

    def mutate_blocked_by_strict(self, repo_name: str, issue_number: int, dependency_id: int, *, add: bool) -> None:
        """Send once by stable Issue ID. A lost reply requires a fresh graph before another write."""
        owner, repo = repo_name.split("/")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        base = f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_number}/dependencies/blocked_by"
        with self._issue_read_mutation(repo_name), github_http_client(subsystem="controller-strict") as client:
            credential = self._credential_for(repo_name, {"issues": "write"})
            if credential.token:
                headers["Authorization"] = f"Bearer {credential.token}"
            if add:
                response = client.post(base, headers=headers, json={"issue_id": dependency_id}, timeout=30)
            else:
                response = client.delete(f"{base}/{dependency_id}", headers=headers, timeout=30)
        if response.status_code not in ({200, 201} if add else {200, 204}):
            response.raise_for_status()
            raise RuntimeError("GitHub returned an ambiguous Issue dependency mutation response")

    def add_sub_issue(
        self,
        repo_name: str,
        parent_issue_number: int,
        sub_issue_number: int,
        sub_issue_id: Optional[int] = None,
    ) -> bool:
        """Register an issue as a native GitHub sub-issue of the parent issue.

        Args:
            repo_name: Repository name ('owner/repo')
            parent_issue_number: Issue number of the parent issue
            sub_issue_number: Issue number of the sub-issue to link
            sub_issue_id: Optional database ID of the sub-issue (if already known)

        Returns:
            bool: True if successfully registered or already registered, False otherwise.
        """
        try:
            owner, repo = repo_name.split("/")

            # Check if already a native sub-issue (idempotency)
            existing_sub_issues = self.get_all_sub_issues(repo_name, parent_issue_number)
            if sub_issue_number in existing_sub_issues:
                logger.debug(f"Issue #{sub_issue_number} is already a sub-issue of #{parent_issue_number}")
                return True

            if sub_issue_id is None:
                sub_issue = self.get_issue(repo_name, sub_issue_number)
                if not sub_issue:
                    logger.warning(f"Could not find issue #{sub_issue_number} to link as sub-issue")
                    return False
                sub_issue_id = getattr(sub_issue, "id", None) or (sub_issue.get("id") if isinstance(sub_issue, dict) else None)
                if not sub_issue_id:
                    logger.warning(f"Issue #{sub_issue_number} missing database ID for sub-issue linking")
                    return False

            client = get_caching_client()
            url = f"https://api.github.com/repos/{owner}/{repo}/issues/{parent_issue_number}/sub_issues"
            credential = self._credential_for(repo_name, {"issues": "write"})
            headers = {
                "Authorization": f"bearer {credential.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            payload = {"sub_issue_id": int(sub_issue_id)}

            with self._issue_read_mutation(repo_name):
                response = _caching_request(client, "POST", url, headers=headers, json=payload, path_template=f"/repos/{owner}/{repo}/issues/{{id}}/sub_issues")
            if response.status_code in (200, 201):
                logger.info(f"Successfully linked issue #{sub_issue_number} as sub-issue of #{parent_issue_number}")
                self.clear_sub_issue_cache()
                return True

            if response.status_code in (409, 422) and "already" in response.text.lower():
                logger.info(f"Issue #{sub_issue_number} is already linked to parent #{parent_issue_number}")
                self.clear_sub_issue_cache()
                return True

            logger.warning(f"Failed to add issue #{sub_issue_number} as sub-issue of #{parent_issue_number}: " f"status={response.status_code}, response={response.text}")
            return False
        except Exception as e:
            logger.warning(f"Failed to add issue #{sub_issue_number} as sub-issue of #{parent_issue_number}: {e}")
            return False

    @retry_with_backoff()
    def add_sub_issue_strict(
        self,
        repo_name: str,
        parent_issue_number: int,
        sub_issue_number: int,
        sub_issue_id: int,
    ) -> None:
        """Materialize a native relationship without flattening API failures.

        A 409/422 response is a definitive structural rejection. Other failures
        remain HTTP errors so callers can retain retryable reconciliation work.
        """
        owner, repo = repo_name.split("/")
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        with self._issue_read_mutation(repo_name), github_http_client(subsystem="controller-strict") as client:
            credential = self._credential_for(repo_name, {"issues": "write"})
            if credential.token:
                headers["Authorization"] = f"Bearer {credential.token}"
            response = client.post(
                f"https://api.github.com/repos/{owner}/{repo}/issues/{parent_issue_number}/sub_issues",
                headers=headers,
                json={"sub_issue_id": sub_issue_id},
                timeout=30,
            )
        if response.status_code in (200, 201):
            self.clear_sub_issue_cache()
            return
        rejection = response.text.lower()
        structural_markers = (
            "cycle",
            "hierarchy",
            "already has a parent",
            "maximum depth",
            "cannot be a sub-issue",
            "cannot add issue",
        )
        if response.status_code in (409, 422) and any(marker in rejection for marker in structural_markers):
            raise InvalidSubIssueRelationshipError(f"GitHub rejected Parent-Issue relationship: {response.text}")
        response.raise_for_status()
        raise RuntimeError("GitHub returned an ambiguous Parent-Issue mutation response")

    def _fetch_sub_issues_data(self, repo_name: str, issue_number: int) -> List[Dict[str, Any]]:
        """Fetch raw sub-issues data from REST API."""
        try:
            owner, repo = repo_name.split("/")
            # Attempt to use GhApi if available, but it might not have the method yet
            # Endpoint: GET /repos/{owner}/{repo}/issues/{issue_number}/sub_issues
            # Using raw caching client for certainty and custom headers if needed

            client = get_caching_client()

            url = f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_number}/sub_issues"
            credential = self._credential_for(repo_name, {"issues": "read"})
            headers = {"Authorization": f"bearer {credential.token}", "Accept": "application/vnd.github.v3+json", "X-GitHub-Api-Version": "2022-11-28"}  # As hinted by user docs

            response = _caching_request(client, "GET", url, headers=headers, path_template=f"/repos/{owner}/{repo}/issues/{{id}}/sub_issues")

            # If 404, it might simply mean no sub-issues or feature not enabled, return empty
            if response.status_code == 404:
                return []

            response.raise_for_status()
            return response.json()

        except Exception as e:
            logger.debug(f"Failed to fetch sub-issues data via REST: {e}")
            return []

    def add_labels(self, repo_name: str, issue_number: int, labels: List[str], item_type: str = "issue") -> None:
        """Add labels to an existing issue or PR.

        Args:
            repo_name: Repository name (owner/repo)
            issue_number: Issue or PR number
            labels: List of labels to add
            item_type: Type of item ('issue' or 'pr'), defaults to 'issue'
        """
        if self.disable_labels:
            logger.debug(f"Labels disabled - skipping add labels {labels} to {item_type} #{issue_number}")
            return

        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})

            # Using add_labels endpoint which appends to existing labels
            # works for both Issues and PRs
            with self._issue_read_mutation(repo_name):
                api.issues.add_labels(owner, repo, issue_number, labels=labels)

            logger.debug(f"Added labels {labels} to {item_type} #{issue_number}")

            # Update cache if issue
            if item_type != "pr":
                # We can't easily know current labels without fetching, but we can try to update blind or invalidate?
                # Invalidating cache is safer.
                with self._open_issues_cache_lock:
                    self._open_issues_cache = None

        except Exception as e:
            logger.error(f"Failed to add labels to {item_type} #{issue_number}: {e}")
            raise

    def try_add_labels(self, repo_name: str, issue_number: int, labels: List[str], item_type: str = "issue") -> bool:
        """Add labels to an existing issue or PR.

        Returns:
            True if labels were successfully added, False if they already exist
        """
        if self.disable_labels:
            logger.debug(f"Labels disabled - skipping add labels {labels} to {item_type} #{issue_number}")
            return True

        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})

            # Use basic get issue to check current labels
            issue_data = api.issues.get(owner, repo, issue_number)
            current_labels = [label["name"] for label in issue_data.get("labels", [])]

            existing_labels = [lbl for lbl in labels if lbl in current_labels]
            if existing_labels:
                logger.info(f"{item_type} #{issue_number} already has label(s) {existing_labels} - skipping")
                return False

            with self._issue_read_mutation(repo_name):
                api.issues.add_labels(owner, repo, issue_number, labels=labels)
            logger.info(f"Added labels {labels} to {item_type} #{issue_number}")

            # Invalidate cache
            if item_type != "pr":
                with self._open_issues_cache_lock:
                    self._open_issues_cache = None

            return True

        except Exception as e:
            logger.error(f"Failed to add labels to {item_type} #{issue_number}: {e}")
            raise

    def remove_labels(self, repo_name: str, item_number: int, labels: List[str], item_type: str = "issue") -> None:
        """Remove labels from an existing issue or PR."""
        if self.disable_labels:
            logger.debug(f"Labels disabled - skipping remove labels {labels} from {item_type} #{item_number}")
            return

        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "write"})

            for label in labels:
                try:
                    with self._issue_read_mutation(repo_name):
                        api.issues.remove_label(owner, repo, item_number, name=label)
                except Exception as e:
                    # Absence is the only idempotent success. Authentication,
                    # transport, and server failures must remain observable to
                    # fail-closed lifecycle gates.
                    status = getattr(e, "status_code", None)
                    if status is None:
                        status = getattr(getattr(e, "response", None), "status_code", None)
                    if status == 404:
                        logger.debug(f"Label {label} was already absent")
                        continue
                    raise

            logger.info(f"Removed labels {labels} from {item_type} #{item_number}")

            # Invalidate cache
            if item_type != "pr":
                with self._open_issues_cache_lock:
                    self._open_issues_cache = None

        except Exception as e:
            logger.error(f"Failed to remove labels from {item_type} #{item_number}: {e}")
            raise

    def has_label(self, repo_name: str, issue_number: int, label: str, item_type: str = "issue") -> bool:
        """Check if an issue or PR has a specific label."""
        if self.disable_labels:
            return False

        try:
            owner, repo = repo_name.split("/")
            api = self.api_for(repo_name, required_permissions={"issues": "read"})

            issue_data = api.issues.get(owner, repo, issue_number)
            current_labels = [lbl["name"] for lbl in issue_data.get("labels", [])]
            return label in current_labels

        except Exception as e:
            logger.error(f"Failed to check labels for {item_type} #{issue_number}: {e}")
            raise

    def search_issues(self, query: str, sort: str = "updated", order: str = "desc") -> List[Any]:
        """Search issues using GitHub Search API.

        Returns:
            List of issue dicts.
        """
        try:
            return self.search_issues_strict(query, sort=sort, order=order)
        except Exception as e:
            logger.error(f"Failed to search issues with query '{query}': {e}")
            return []

    def search_issues_strict(self, query: str, sort: str = "updated", order: str = "desc") -> List[Any]:
        """Search issues using GitHub Search API, preserving lookup failures.

        Unlike `search_issues`, this lets the caller distinguish a genuine
        zero-result search from a transport/API failure: it raises instead of
        swallowing the exception into an empty list.
        """
        logger.info(f"Searching issues with query: '{query}'")
        api = get_ghapi_client(self.token)
        # api.search.issues_and_pull_requests(q, sort, order, ...)
        # returns { 'total_count': ..., 'incomplete_results': ..., 'items': [...] }
        result = api.search.issues_and_pull_requests(q=query, sort=sort, order=order)
        return result.get("items", [])

    def _search_issues_by_title(self, repo_name: str, search_title: str) -> Optional[int]:
        """Search for an open issue by title using fuzzy matching."""
        try:
            issues = self.get_open_issues(repo_name)
            search_title_lower = search_title.lower()

            def get_title(issue):
                return getattr(issue, "title", None) or issue.get("title", "")

            def get_number(issue):
                return getattr(issue, "number", None) or issue.get("number")

            # First try exact match (case-insensitive)
            for issue in issues:
                t = get_title(issue)
                if t.lower() == search_title_lower:
                    logger.debug(f"Found exact match for title '{search_title}': issue #{get_number(issue)}")
                    return get_number(issue)

            # Then try partial match
            for issue in issues:
                issue_title_lower = get_title(issue).lower()

                min_length = min(len(search_title_lower), len(issue_title_lower))
                threshold = max(5, min_length * 0.5)

                if len(search_title_lower) >= threshold and search_title_lower in issue_title_lower:
                    logger.debug(f"Found partial match for title '{search_title}': issue #{get_number(issue)}")
                    return get_number(issue)
                elif len(issue_title_lower) >= threshold and issue_title_lower in search_title_lower:
                    logger.debug(f"Found partial match for title '{search_title}': issue #{get_number(issue)}")
                    return get_number(issue)

            logger.debug(f"No match found for title '{search_title}'")
            return None

        except Exception as e:
            logger.warning(f"Failed to search for issue by title '{search_title}': {e}")
            return None

    def check_issue_dependencies_resolved(self, repo_name: str, dependencies: List[int]) -> List[int]:
        """Check which of the given issue dependencies are resolved (closed)."""
        if not dependencies:
            return []

        unresolved = []
        for issue_num in dependencies:
            try:
                # Use get_issue which is already updated to use GhApi
                issue = self.get_issue(repo_name, issue_num)
                if not issue:
                    # Can't find it, assume unresolved
                    unresolved.append(issue_num)
                    continue

                issue_details = self.get_issue_details(issue)
                state = issue_details.get("state", "open")
                if state == "open":
                    unresolved.append(issue_num)
                    logger.debug(f"Dependency issue #{issue_num} is still open")
                else:
                    logger.debug(f"Dependency issue #{issue_num} is closed (resolved)")
            except Exception as e:
                logger.warning(f"Failed to check dependency issue #{issue_num}: {e}")
                unresolved.append(issue_num)

        return unresolved
