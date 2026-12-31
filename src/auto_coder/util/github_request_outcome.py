"""Typed, secret-safe observations for traffic at the GitHub HTTP boundary."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from functools import partial
from types import FrameType
from typing import Iterator, cast
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..github_api_log import emit_github_api_event
from ..github_quota_identity import GitHubQuotaIdentity, observe_user_identity, quota_identity_for
from ..logger_config import get_logger

logger = get_logger(__name__)


class GitHubApiOutcome(str, Enum):
    SUCCESS = "success"
    AUTHENTICATION_FAILURE = "authentication_failure"
    PRIMARY_THROTTLED = "primary_throttled"
    SECONDARY_THROTTLED = "secondary_throttled"
    THROTTLED = "throttled"
    FORBIDDEN = "forbidden_unclassified"
    REMOTE_ERROR = "remote_error"
    TRANSPORT_FAILURE = "transport_failure"
    REFUSED = "refused"


class DeliveryCertainty(str, Enum):
    DEFINITELY_NOT_SENT = "definitely_not_sent"
    HTTP_RESPONSE_RECEIVED = "http_response_received"
    INDETERMINATE = "indeterminate_after_possible_send"


class RequestProvenance(str, Enum):
    NETWORK = "network"
    LOCAL_CACHE = "local_cache"


@dataclass(frozen=True)
class GitHubResponseMetadata:
    retry_after_seconds: float | None = None
    rate_limit_limit: int | None = None
    rate_limit_remaining: int | None = None
    rate_limit_used: int | None = None
    rate_limit_reset: float | None = None
    rate_limit_resource: str | None = None
    github_request_id: str | None = None


@dataclass(frozen=True)
class GitHubRequestContext:
    operation_id: str
    attempt_id: str
    subsystem: str
    api_origin: str
    method: str
    kind: str
    endpoint_template: str
    repository: str | None = None
    item: str | None = None
    cache_mode: str = "normal"
    strict_read: bool = False
    quota: GitHubQuotaIdentity = field(default_factory=GitHubQuotaIdentity)
    started_at: str | None = None
    graphql_operation: str | None = None
    caller: str | None = None


@dataclass(frozen=True)
class GitHubRequestOutcome:
    context: GitHubRequestContext
    status: int | None
    classification: GitHubApiOutcome
    provenance: RequestProvenance
    delivery: DeliveryCertainty
    metadata: GitHubResponseMetadata
    elapsed_ms: float
    message: str | None = None
    documentation_url: str | None = None


class GitHubRequestError(RuntimeError):
    """A GitHub failure retaining its typed outcome without exposing payloads."""

    def __init__(self, outcome: GitHubRequestOutcome) -> None:
        self.outcome = outcome
        self.status_code = outcome.status
        super().__init__(f"GitHub request failed: {outcome.classification.value}")


class GitHubRequestRefused(GitHubRequestError):
    """An admission decision made before the transport sent any bytes."""


@dataclass
class RequestCapture:
    """Keep the first matching wire attempt and its own body classification."""

    method: str
    endpoint_template: str
    repository: str | None
    private_values: tuple[str, ...] = field(repr=False)
    outcome: GitHubRequestOutcome | None = None

    def observe(self, outcome: GitHubRequestOutcome) -> None:
        context = outcome.context
        if (context.method, context.endpoint_template, context.repository) != (self.method, self.endpoint_template, self.repository):
            return
        if self.outcome is None or self.outcome.context.attempt_id == context.attempt_id:
            self.outcome = outcome

    def safe_metadata(self, metadata: GitHubResponseMetadata, credentials: tuple[str, ...]) -> GitHubResponseMetadata:
        # An untrusted response can echo even a syntactically valid token or
        # part of the private request. Filter before logging or retaining it.
        identifier = metadata.github_request_id
        if identifier is None:
            return metadata
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:-]{0,127}", identifier):
            return replace(metadata, github_request_id=None)
        key = identifier.casefold()
        if any(value and (key in value.casefold() or value.casefold() in key) for value in credentials):
            return replace(metadata, github_request_id=None)
        # Compare contiguous spans of the bounded ID, independent of any
        # surrounding text. Eight characters avoid incidental short words
        # and individual four-digit hex groups in GitHub request IDs.
        span = 8
        for value in self.private_values:
            private = value.casefold()
            if key in private or (private and private in key and not re.fullmatch(r"[0-9a-f]{1,4}", private)):
                return replace(metadata, github_request_id=None)
            if any(key[i : i + span] in private for i in range(len(key) - span + 1)):
                return replace(metadata, github_request_id=None)
        return metadata


_request_capture: ContextVar[RequestCapture | None] = ContextVar("github_request_capture", default=None)


@contextmanager
def capture_github_request(method: str, endpoint: str, *, private_values: tuple[str, ...]) -> Iterator[RequestCapture]:
    """Observe one operation without replacing admission or governor hooks."""
    _, template, repository, _ = _safe_endpoint(httpx.URL(endpoint))
    capture = RequestCapture(method, template, repository, private_values)
    token = _request_capture.set(capture)
    try:
        yield capture
    except GitHubRequestRefused as exc:
        # An admission refusal has no wire event. A redirect or credential
        # checkout can also be refused inside this same operation.
        capture.observe(exc.outcome)
        raise
    finally:
        _request_capture.reset(token)
        capture.private_values = ()


class GitHubReadCancelled(RuntimeError):
    """An unsent read whose caller can now use local observation evidence."""


class GitHubMutationAuthorityRetry(RuntimeError):
    """An unsent request needs new credential proof after admission waited."""


_interrupt_in_flight = ContextVar("interrupt_github_read", default=False)
_read_cancellation: ContextVar[Callable[[GitHubRequestContext], bool] | None] = ContextVar("github_read_cancellation", default=None)


@dataclass(frozen=True)
class _MutationAuthorityGuard:
    prepare: Callable[[httpx.Request, GitHubRequestContext], None]
    revalidate: Callable[[httpx.Request, GitHubRequestContext], None]


_mutation_authority_guards: ContextVar[tuple[_MutationAuthorityGuard, ...]] = ContextVar("github_mutation_authority_guards", default=())


@contextmanager
def guard_github_mutations(prepare: Callable[[httpx.Request, GitHubRequestContext], None], revalidate: Callable[[httpx.Request, GitHubRequestContext], None]) -> Iterator[None]:
    """Revalidate and bind scoped controller authority at the actual wire boundary.

    Proof reads run before admission reserves the governor's single wire slot.
    Final revalidation is local-only and runs after admission, just before send.
    Nested critical sections retain every outer guard.
    """
    token = _mutation_authority_guards.set((*_mutation_authority_guards.get(), _MutationAuthorityGuard(prepare, revalidate)))
    try:
        yield
    finally:
        _mutation_authority_guards.reset(token)


@contextmanager
def cancel_github_reads_when(predicate: Callable[[GitHubRequestContext], bool], *, interrupt_in_flight: bool = False) -> Iterator[None]:
    """Scope cancellation to one observation operation, including its thread."""
    interrupt = _interrupt_in_flight.set(interrupt_in_flight)
    token = _read_cancellation.set(predicate)
    try:
        yield
    finally:
        _read_cancellation.reset(token)
        _interrupt_in_flight.reset(interrupt)


def _startup_mint(context: GitHubRequestContext) -> bool:
    # Credential checkout for startup inspection may stop only before send.
    return _interrupt_in_flight.get() and context.subsystem == "controller-auth" and context.method == "POST" and context.endpoint_template == "/app/installations/{id}/access_tokens"


def github_read_cancellation_requested(context: GitHubRequestContext) -> bool:
    predicate = _read_cancellation.get()
    if predicate is None or (context.kind != "read" and not _startup_mint(context)):
        return False
    try:
        return predicate(context)
    except Exception:
        # Unavailable advisory evidence cannot replace an authoritative read
        # or poison the shared governor's durable coordination state.
        logger.debug("Local read cancellation evidence unavailable; retaining the authoritative read")
        return False


def is_issue_resource_read(context: GitHubRequestContext, repository: str, number: int) -> bool:
    """Exclude list, relationship, comment, PR, and mutation requests."""
    return context.method == "GET" and context.repository == repository and context.item == str(number) and context.endpoint_template == f"/repos/{repository}/issues/{{id}}"


AdmissionHook = Callable[[GitHubRequestContext], bool | None]
ObservationHook = Callable[[GitHubRequestOutcome], None]

_state = threading.local()
_boundary_lock = threading.Lock()
_admission_hook: AdmissionHook | None = None
_observation_hook: ObservationHook | None = None


def configure_github_request_boundary(
    admission_hook: AdmissionHook | None = None,
    observation_hook: ObservationHook | None = None,
) -> None:
    """Install the process-wide controller boundary used by every GitHub adapter."""
    global _admission_hook, _observation_hook
    with _boundary_lock:
        _admission_hook = admission_hook
        _observation_hook = observation_hook


def boundary_hooks() -> tuple[AdmissionHook | None, ObservationHook | None]:
    """Return one consistent snapshot of the configured hooks."""
    with _boundary_lock:
        return _admission_hook, _observation_hook


def _wire_outcomes() -> list[GitHubRequestOutcome]:
    """Return this thread's pending-observation list, creating it if absent.

    A plain ``getattr(_state, "wire_outcomes", [])`` returns a throwaway list
    on a fresh thread: appending to it is silently discarded because nothing
    ever assigns it back onto ``_state``. Every mutator must go through this
    helper so the list a wire attempt appends to is the same list a later
    response hook reads from, with no caller-side setup required first.
    """
    outcomes = getattr(_state, "wire_outcomes", None)
    if outcomes is None:
        outcomes = []
        _state.wire_outcomes = outcomes
    return outcomes


def begin_operation() -> None:
    _state.wire_outcomes = []


def take_wire_outcomes() -> list[GitHubRequestOutcome]:
    outcomes = _wire_outcomes()
    _state.wire_outcomes = []
    return list(outcomes)


def _optional_nonnegative_number(value: str | None, integer: bool = False) -> float | int | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0 or (integer and not number.is_integer()):
        return None
    return int(number) if integer else number


def _retry_after(value: str | None, now: datetime | None = None) -> float | None:
    numeric = _optional_nonnegative_number(value)
    if numeric is not None:
        return float(numeric)
    if value is None:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        delay = (parsed.astimezone(timezone.utc) - (now or datetime.now(timezone.utc))).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None
    return delay if math.isfinite(delay) and delay >= 0 else None


def response_metadata(headers: Mapping[str, str]) -> GitHubResponseMetadata:
    try:
        lowered = {key.lower(): value for key, value in headers.items()}
    except TypeError:
        # A response adapter without a concrete mapping has no trustworthy
        # metadata; unavailable is deliberately different from zero.
        lowered = {}
    return GitHubResponseMetadata(
        retry_after_seconds=_retry_after(lowered.get("retry-after")),
        rate_limit_limit=cast(int | None, _optional_nonnegative_number(lowered.get("x-ratelimit-limit"), True)),
        rate_limit_remaining=cast(int | None, _optional_nonnegative_number(lowered.get("x-ratelimit-remaining"), True)),
        rate_limit_used=cast(int | None, _optional_nonnegative_number(lowered.get("x-ratelimit-used"), True)),
        rate_limit_reset=_optional_nonnegative_number(lowered.get("x-ratelimit-reset")),
        rate_limit_resource=lowered.get("x-ratelimit-resource"),
        github_request_id=lowered.get("x-github-request-id"),
    )


_SECONDARY = re.compile(r"secondary rate limit|abuse detection", re.IGNORECASE)


def classify_response(status: int, metadata: GitHubResponseMetadata, errors: object = None, message: str = "") -> GitHubApiOutcome:
    error_entries = errors if isinstance(errors, list) else []
    error_messages = [str(entry.get("message", "")) for entry in error_entries if isinstance(entry, dict)]
    error_types: list[str] = []
    for entry in error_entries:
        if not isinstance(entry, dict):
            continue
        error_types.append(str(entry.get("type", "")))
        extensions = entry.get("extensions")
        if isinstance(extensions, dict):
            error_types.extend(str(extensions.get(key, "")) for key in ("type", "code"))
    combined = " ".join([message, *error_messages])
    primary = metadata.rate_limit_remaining == 0
    secondary = metadata.retry_after_seconds is not None or bool(_SECONDARY.search(combined))
    graphql_throttle = any(value.upper() == "RATE_LIMITED" for value in error_types) or secondary or (bool(error_entries) and primary)
    if status == 401:
        return GitHubApiOutcome.AUTHENTICATION_FAILURE
    if status == 403:
        if primary:
            return GitHubApiOutcome.PRIMARY_THROTTLED
        if secondary:
            return GitHubApiOutcome.SECONDARY_THROTTLED
        return GitHubApiOutcome.FORBIDDEN
    if status == 429:
        if primary:
            return GitHubApiOutcome.PRIMARY_THROTTLED
        if secondary:
            return GitHubApiOutcome.SECONDARY_THROTTLED
        return GitHubApiOutcome.THROTTLED
    if error_entries:
        # A successful HTTP response can still carry a GraphQL throttle.
        # On other HTTP failures, generic errors/quota/Retry-After metadata
        # must not override the status (403/429 were handled above).
        if 200 <= status < 300 and graphql_throttle:
            return GitHubApiOutcome.PRIMARY_THROTTLED if primary else GitHubApiOutcome.SECONDARY_THROTTLED if secondary else GitHubApiOutcome.THROTTLED
        return GitHubApiOutcome.REMOTE_ERROR
    return GitHubApiOutcome.SUCCESS if status < 400 else GitHubApiOutcome.REMOTE_ERROR


def normalize_api_origin(origin: str) -> str:
    """Return a credential-free canonical scheme/host/port API origin."""
    parts = urlsplit(origin)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    default_port = (scheme == "https" and parts.port == 443) or (scheme == "http" and parts.port == 80)
    authority = host if parts.port is None or default_port else f"{host}:{parts.port}"
    return urlunsplit((scheme, authority, "", "", ""))


def _safe_endpoint(url: httpx.URL) -> tuple[str, str, str | None, str | None]:
    parts = urlsplit(str(url))
    path = parts.path
    segments = path.strip("/").split("/")
    repository = "/".join(segments[1:3]) if len(segments) >= 3 and segments[0] == "repos" else None
    item_match = re.search(r"/(?:issues|pulls)/(\d+)(?:/|$)", path)
    template = re.sub(r"(?<=/)(\d+)(?=/|$)", "{id}", path)
    return normalize_api_origin(str(url)), template, repository, item_match.group(1) if item_match else None


def _sensitive_endpoint(path: str) -> bool:
    lowered = path.lower()
    sensitive_actions_payload = "/actions/" in lowered and any(segment in lowered for segment in ("/artifacts", "/jobs/"))
    return (
        sensitive_actions_payload
        or lowered in ("/app", "/user")
        or any(
            value in lowered
            for value in (
                "/actions/secrets",
                "/app/installations",
                "/access_tokens",
                "/actions/artifacts",
                "/actions/jobs",
            )
        )
    )


def _redact_message(message: str, credentials: tuple[str, ...]) -> str:
    result = message
    for credential in credentials:
        if credential:
            result = result.replace(credential, "[REDACTED]")
    result = re.sub(r"(?i)(authorization|cookie|token|secret|private[_ -]?key)\s*[:=]\s*\S+", r"\1=[REDACTED]", result)
    result = re.sub(r"https?://[^\s?]+\?\S+", "[REDACTED_URL]", result)
    return result[:1024]


def safe_error_details(response: httpx.Response, credentials: tuple[str, ...]) -> tuple[str | None, str | None]:
    if _sensitive_endpoint(response.request.url.path):
        return None, None
    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError):
        return None, None
    if not isinstance(body, dict):
        return None, None
    message = body.get("message")
    documentation = body.get("documentation_url")
    safe_message = _redact_message(str(message), credentials) if isinstance(message, str) else None
    safe_documentation = None
    if isinstance(documentation, str):
        parts = urlsplit(documentation)
        safe_documentation = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return safe_message, safe_documentation


def log_outcome(outcome: GitHubRequestOutcome, event: str) -> None:
    payload = asdict(outcome)
    payload["event"] = event
    logger.bind(github_request=payload).debug("github_request_diagnostic {}", json.dumps(payload, default=str, sort_keys=True))


def _api_caller() -> str | None:
    """Locate the nearest application caller without retaining stack frames."""
    frame: FrameType | None = sys._getframe(1)
    try:
        for _ in range(40):
            if frame is None:
                break
            module = str(frame.f_globals.get("__name__", ""))
            function = frame.f_code.co_name
            if module.startswith(("auto_coder.", "src.auto_coder.")) and module != __name__ and function not in ("__call__", "_caching_request", "_strict_request"):
                return f"{module}:{function}:{frame.f_lineno}"
            frame = frame.f_back
    finally:
        del frame
    return None


def _access_context(context: GitHubRequestContext, request: httpx.Request, graphql_operation: str | None = None) -> GitHubRequestContext:
    """Attribute the actual dispatched credential, after authority rebinding."""
    try:
        return replace(
            context,
            quota=quota_identity_for(request.headers.get("authorization", ""), context.api_origin),
            started_at=datetime.now(timezone.utc).isoformat(),
            graphql_operation=graphql_operation,
            caller=_api_caller(),
        )
    except Exception:
        # Observation failures must not change request admission or dispatch.
        return context


def _access_event(context: GitHubRequestContext, event: str, outcome: GitHubRequestOutcome | None = None) -> None:
    """Emit only allowed metadata; no request/response bodies or error text."""
    try:
        capture = _request_capture.get()
        if capture is not None and outcome is not None and outcome.provenance is RequestProvenance.NETWORK:
            capture.observe(outcome)
        payload: dict[str, object] = {
            "event": event,
            "operation_id": context.operation_id,
            "attempt_id": context.attempt_id,
            "subsystem": context.subsystem,
            "api_origin": context.api_origin,
            "method": context.method,
            "kind": context.kind,
            "endpoint_template": context.endpoint_template,
            "repository": context.repository,
            "item": context.item,
            "cache_mode": context.cache_mode,
            "strict_read": context.strict_read,
            "started_at": context.started_at,
            "graphql_operation": context.graphql_operation,
            "caller": context.caller,
            **asdict(context.quota),
        }
        if outcome is not None:
            payload.update(
                status=outcome.status,
                classification=outcome.classification.value,
                provenance=outcome.provenance.value,
                delivery=outcome.delivery.value,
                elapsed_ms=outcome.elapsed_ms,
                **asdict(outcome.metadata),
            )
        emit_github_api_event(payload)
    except Exception:
        # The diagnostic sink is never a request gate or a retry trigger.
        pass


def _access_response_detail(response: httpx.Response, base: GitHubRequestOutcome, body: object, errors: object, raw_message: str) -> None:
    """Enrich the matching wire receipt without counting another send."""
    try:
        if base.provenance is RequestProvenance.LOCAL_CACHE:
            # Cached quota headers are historical, never fresh observations.
            context = _access_context(base.context, response.request)
            cached = replace(base, context=context, metadata=GitHubResponseMetadata())
            _access_event(context, "local_cache_hit", cached)
            return
        context = base.context
        if base.status == 200 and context.method == "GET" and response.request.url.path.rstrip("/") == "/user" and isinstance(body, dict):
            account_id = body.get("id")
            if type(account_id) is int and account_id > 0:
                identity = observe_user_identity(response.request.headers.get("authorization", ""), context.api_origin, account_id)
                context = replace(context, quota=identity)
        classification = classify_response(base.status if base.status is not None else response.status_code, base.metadata, errors, raw_message)
        if classification != base.classification or context.quota != base.context.quota:
            # Preserve original status/metadata even when Hishel returns a 200
            # assembled from a conditional 304 and a cached response body.
            detail = replace(base, context=context, classification=classification)
            _access_event(context, "wire_detail", detail)
    except Exception:
        pass


async def _read_getaddrinfo(host: bytes | str | None, port: bytes | str | int | None, *, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0) -> list:
    """Only the system lookup may outlive a cancelled startup exchange."""
    result: Future[list] = Future()

    def lookup() -> None:
        if not result.set_running_or_notify_cancel():
            return
        try:
            result.set_result(socket.getaddrinfo(host, port, family, type, proto, flags))
        except Exception as exc:
            result.set_exception(exc)

    # Runner.close and interpreter shutdown both join executor workers.
    # A late result cannot resume the cancelled HTTP task or open a socket.
    threading.Thread(target=lookup, name="startup-getaddrinfo", daemon=True).start()
    return await asyncio.wrap_future(result)


def _read_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    # Preserve native asynchronous resolvers on alternative loop policies.
    if type(loop).getaddrinfo is asyncio.BaseEventLoop.getaddrinfo:
        loop.getaddrinfo = _read_getaddrinfo  # type: ignore[method-assign]
    return loop


class _ReadSession:
    """One synchronous owner runs all its async wire operations on one loop."""

    def __init__(self) -> None:
        self.thread = threading.current_thread()
        self.runner = asyncio.Runner(loop_factory=_read_loop)
        self.transport: httpx.AsyncHTTPTransport | None = None

    def close(self) -> None:
        try:
            if self.transport is not None:
                self.runner.run(self.transport.aclose())
        finally:
            self.runner.close()


_page_session: ContextVar[_ReadSession | None] = ContextVar("github_page_session", default=None)


@contextmanager
def paginated_github_reads() -> Iterator[None]:
    """Keep a single resource's pool local to its synchronous pagination loop."""
    if not _interrupt_in_flight.get():
        yield
        return
    session = _ReadSession()
    token = _page_session.set(session)
    try:
        yield
    finally:
        _page_session.reset(token)
        session.close()


class DiagnosticTransport(httpx.BaseTransport):
    """Instrument each actual send below hishel's caching controller."""

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        admission_hook: AdmissionHook | None = None,
        observation_hook: ObservationHook | None = None,
        subsystem: str = "ghapi",
        api_origin: str = "https://api.github.com",
        *,
        resolve_boundary_at_send: bool = False,
        read_factory: Callable[[], httpx.AsyncHTTPTransport] | None = None,
    ) -> None:
        self._read_factory = httpx.AsyncHTTPTransport if transport is None else read_factory
        self._transport = transport or httpx.HTTPTransport()
        self._admission_hook = admission_hook
        self._observation_hook = observation_hook
        self._subsystem = subsystem
        self._api_origin = normalize_api_origin(api_origin)
        self._resolve_boundary_at_send = resolve_boundary_at_send

    async def _interruptible_read(self, request: httpx.Request, context: GitHubRequestContext, session: _ReadSession) -> httpx.Response:
        """Own the wire exchange through cancellation, including a stalled body.

        Only the default wire adapter changes. Admission, cache and response
        observation stay on the calling thread, as do all family store writes.
        """
        response: httpx.Response | None = None
        started = time.monotonic()

        async def exchange() -> httpx.Response:
            nonlocal response
            if session.transport is None:
                assert self._read_factory is not None
                session.transport = self._read_factory()
            if github_read_cancellation_requested(context):
                raise GitHubReadCancelled("Startup read interrupted before dispatch")
            wire = httpx.Request(request.method, request.url, headers=request.headers, stream=httpx.ByteStream(request.read()), extensions=request.extensions)
            response = await session.transport.handle_async_request(wire)
            response.request = request
            try:
                # Preserve raw bytes for Hishel and HTTPX content decoding.
                body = b"".join([chunk async for chunk in response.aiter_raw()])
                return httpx.Response(response.status_code, headers=response.headers, stream=httpx.ByteStream(body), extensions=response.extensions)
            finally:
                await response.aclose()

        task = asyncio.create_task(exchange())
        try:
            while not task.done():
                if github_read_cancellation_requested(context):
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise httpx.ReadError("Startup read interrupted during shutdown", request=request)
                await asyncio.wait({task}, timeout=0.05)
            return task.result()
        except Exception as exc:
            if response is None:
                raise
            # Do not lose throttle headers if the body was interrupted.
            metadata = response_metadata(response.headers)
            base = GitHubRequestOutcome(context, response.status_code, classify_response(response.status_code, metadata), RequestProvenance.NETWORK, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, metadata, (time.monotonic() - started) * 1000)
            raise GitHubRequestError(finalize_read_failure(response, base, self._observation_hook, exc)) from exc

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._resolve_boundary_at_send:
            # Authentication clients can predate engine/governor construction.
            # Capture one pair per attempt, including its later body observation.
            admission, observation = boundary_hooks()
            response = DiagnosticTransport(self._transport, admission, observation, self._subsystem, self._api_origin, read_factory=self._read_factory).handle_request(request)
            response.extensions["auto_coder_observation_hook"] = observation
            return response
        origin, endpoint, repository, item = _safe_endpoint(request.url)
        # Redirected artifact bytes are not GitHub API traffic.  httpx removes
        # Authorization on cross-origin redirects; bypassing here also prevents
        # signed URLs and foreign quota-looking headers entering diagnostics.
        if origin != self._api_origin:
            return self._transport.handle_request(request)
        strict_read = "strict" in self._subsystem and request.method in ("GET", "HEAD")
        method = request.method.upper()
        kind = "read" if method in ("GET", "HEAD", "OPTIONS") else "mutation"
        graphql_operation: str | None = None
        if request.url.path.rstrip("/").endswith("/graphql") and method == "POST":
            # Classification is entirely local and the document is never logged.
            try:
                # Hishel reconstructs even JSON bodies as streams. Reading here
                # buffers the document and preserves a replayable body for sending.
                payload = json.loads(request.read())
                document = payload.get("query", "") if isinstance(payload, dict) else ""
                stripped = re.sub(r"(?s)^\s*(?:#[^\n]*\n\s*)*", "", document)
                kind = "read" if re.match(r"(?i)^(?:query\b|\{)", stripped) else "mutation"
                operation = re.match(r"(?:query|mutation)\s+([A-Za-z_][A-Za-z_0-9]*)", stripped)
                graphql_operation = operation.group(1)[:128] if operation else "sha256:" + hashlib.sha256(document.encode()).hexdigest()[:16]
            except (TypeError, ValueError, UnicodeDecodeError):
                kind = "mutation"
        guards = _mutation_authority_guards.get() if kind == "mutation" else ()
        operation_id = str(request.extensions.get("auto_coder_operation_id", uuid.uuid4()))

        def refuse_authority(context: GitHubRequestContext) -> GitHubRequestRefused:
            outcome = GitHubRequestOutcome(context, None, GitHubApiOutcome.REFUSED, RequestProvenance.NETWORK, DeliveryCertainty.DEFINITELY_NOT_SENT, GitHubResponseMetadata(), 0.0, "Controller authority changed or is unavailable before dispatch")
            log_outcome(outcome, "controller_authority_refused")
            if self._observation_hook:
                self._observation_hook(outcome)
            return GitHubRequestRefused(outcome)

        for preparation in range(3):
            context = GitHubRequestContext(operation_id, str(uuid.uuid4()), self._subsystem, origin, method, kind, endpoint, repository, item, "bypass" if strict_read else "normal", strict_read)
            if _startup_mint(context) and github_read_cancellation_requested(context):
                raise GitHubReadCancelled("Startup credential checkout interrupted before admission")
            try:
                for guard in guards:
                    guard.prepare(request, context)
            except Exception as exc:
                raise refuse_authority(context) from exc
            if self._admission_hook is not None and self._admission_hook(context) is False:
                outcome = GitHubRequestOutcome(context, None, GitHubApiOutcome.REFUSED, RequestProvenance.NETWORK, DeliveryCertainty.DEFINITELY_NOT_SENT, GitHubResponseMetadata(), 0.0)
                log_outcome(outcome, "refused")
                if self._observation_hook:
                    self._observation_hook(outcome)
                raise GitHubRequestRefused(outcome)
            try:
                for guard in guards:
                    guard.revalidate(request, context)
            except GitHubMutationAuthorityRetry as exc:
                refused = refuse_authority(context)
                # The typed definitely-unsent outcome releases this exact
                # admission reservation before any credential-proof GET. No
                # effect has been sent or is being replayed by this bounded loop.
                if preparation == 2:
                    raise refused from exc
                continue
            except Exception as exc:
                raise refuse_authority(context) from exc
            break
        header_credentials = tuple(value for key, value in request.headers.items() if key.lower() in ("authorization", "cookie"))
        credentials = header_credentials + tuple(part for value in header_credentials for part in value.split() if len(part) >= 4)
        context = _access_context(context, request, graphql_operation)
        if _interrupt_in_flight.get() and github_read_cancellation_requested(context):
            # Admission may have completed just as shutdown closed the gate.
            # Release only this unsent attempt, without charging a wire read.
            if self._observation_hook:
                self._observation_hook(GitHubRequestOutcome(context, None, GitHubApiOutcome.REFUSED, RequestProvenance.NETWORK, DeliveryCertainty.DEFINITELY_NOT_SENT, GitHubResponseMetadata(), 0.0))
            raise GitHubReadCancelled("Startup read interrupted after admission")
        started = time.monotonic()
        _access_event(context, "wire_start")
        logger.bind(github_request=asdict(context)).debug("github_request_diagnostic wire_attempt")
        try:
            if self._read_factory is not None and _interrupt_in_flight.get() and context.kind == "read":
                # Only the synchronous pagination owner may reuse its loop.
                # A copied context in another worker gets a one-shot session.
                pages = _page_session.get()
                reuse = pages is not None and pages.thread is threading.current_thread() and self._subsystem == "controller-issue-read"
                with nullcontext(pages) if reuse else closing(_ReadSession()) as session:
                    assert session is not None
                    response = session.runner.run(self._interruptible_read(request, context, session), context=copy_context())
            else:
                response = self._transport.handle_request(request)
        except GitHubRequestError as exc:
            _access_event(context, "wire_failure", replace(exc.outcome, context=context))
            raise
        except Exception as exc:
            outcome = GitHubRequestOutcome(context, None, GitHubApiOutcome.TRANSPORT_FAILURE, RequestProvenance.NETWORK, DeliveryCertainty.INDETERMINATE, GitHubResponseMetadata(), (time.monotonic() - started) * 1000, _redact_message(str(exc), credentials))
            _access_event(context, "wire_failure", outcome)
            log_outcome(outcome, "transport_failure")
            # No httpx response is returned on this path, so no "response" event
            # hook will ever run to pop this outcome off the pending-observation
            # list. Deliver it to the governor directly instead of queuing it,
            # so a later, unrelated response never mistakenly pops it as its own.
            if self._observation_hook:
                self._observation_hook(outcome)
            raise GitHubRequestError(outcome) from exc
        except BaseException:
            # Cancellation leaves delivery uncertain; keep its original semantics.
            cancelled = GitHubRequestOutcome(context, None, GitHubApiOutcome.TRANSPORT_FAILURE, RequestProvenance.NETWORK, DeliveryCertainty.INDETERMINATE, GitHubResponseMetadata(), (time.monotonic() - started) * 1000)
            _access_event(context, "wire_failure", cancelled)
            raise
        metadata = response_metadata(response.headers)
        capture = _request_capture.get()
        if capture is not None:
            metadata = capture.safe_metadata(metadata, credentials)
        outcome = GitHubRequestOutcome(context, response.status_code, classify_response(response.status_code, metadata), RequestProvenance.NETWORK, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, metadata, (time.monotonic() - started) * 1000)
        # Record every raw response here, before redirects, cache reconstruction
        # or body handling can drop an intermediate attempt or change its status.
        _access_event(context, "wire_response", outcome)
        _wire_outcomes().append(outcome)
        return response

    def close(self) -> None:
        self._transport.close()


def github_http_client(
    *,
    subsystem: str,
    api_origin: str = "https://api.github.com",
    timeout: float | httpx.Timeout = 30.0,
    follow_redirects: bool = False,
    transport: httpx.BaseTransport | None = None,
    admission_hook: AdmissionHook | None = None,
    observation_hook: ObservationHook | None = None,
) -> httpx.Client:
    """Build an uncached client whose GitHub-origin sends share one boundary."""
    configured_admission, configured_observation = boundary_hooks()
    admission = admission_hook if admission_hook is not None else configured_admission
    observation = observation_hook if observation_hook is not None else configured_observation

    def observe(response: httpx.Response) -> None:
        outcomes = _wire_outcomes()
        if not outcomes:
            return
        base = outcomes.pop()
        try:
            response.read()
        except Exception as exc:
            finalize_read_failure(response, base, observation, exc)
            raise
        finalize_response(response, base, observation)

    return httpx.Client(
        transport=DiagnosticTransport(transport, admission, observation, subsystem, api_origin),
        timeout=timeout,
        follow_redirects=follow_redirects,
        event_hooks={"response": [observe]},
    )


class _OwnedClient(httpx.Client):
    """Pair each HTTPX-selected environment route with the same async options."""

    def __init__(self) -> None:
        self.proxy_reads: dict[httpx.BaseTransport, Callable[[], httpx.AsyncHTTPTransport]] = {}
        super().__init__(timeout=30)

    def _init_proxy_transport(self, proxy: httpx.Proxy, *args, **options) -> httpx.BaseTransport:
        transport = super()._init_proxy_transport(proxy, *args, **options)
        options["proxy"] = proxy
        self.proxy_reads[transport] = partial(httpx.AsyncHTTPTransport, *args, **options)
        return transport


def instrument_github_client(
    client: httpx.Client | None,
    *,
    subsystem: str,
    api_origin: str = "https://api.github.com",
    resolve_boundary_at_send: bool = False,
) -> httpx.Client:
    """Leave injected transports intact, including caller-supplied mounts."""
    proxy_reads = None
    if client is None:
        client = _OwnedClient()
        proxy_reads = client.proxy_reads
    transport = getattr(client, "_transport", None)
    if transport is None or not hasattr(transport, "handle_request"):
        return client
    admission, observation = boundary_hooks()
    client._transport = DiagnosticTransport(transport, admission, observation, subsystem, api_origin, resolve_boundary_at_send=resolve_boundary_at_send, read_factory=httpx.AsyncHTTPTransport if proxy_reads is not None else None)  # type: ignore[attr-defined]
    # httpx may install environment-proxy transports as URL mounts.  They are
    # equally real wire routes and therefore must not bypass admission.
    for pattern, mounted in list(getattr(client, "_mounts", {}).items()):
        if mounted is not None and hasattr(mounted, "handle_request"):
            client._mounts[pattern] = DiagnosticTransport(mounted, admission, observation, subsystem, api_origin, resolve_boundary_at_send=resolve_boundary_at_send, read_factory=proxy_reads[mounted] if proxy_reads is not None else None)  # type: ignore[attr-defined]

    def observe(response: httpx.Response) -> None:
        outcomes = _wire_outcomes()
        if not outcomes:
            return
        base = outcomes.pop()
        response_observation = response.extensions.pop("auto_coder_observation_hook", observation)
        try:
            response.read()
        except Exception as exc:
            finalize_read_failure(response, base, response_observation, exc)
            raise
        finalize_response(response, base, response_observation)

    client.event_hooks["response"].append(observe)
    return client


def finalize_read_failure(
    response: httpx.Response,
    base: GitHubRequestOutcome,
    observation_hook: ObservationHook | None,
    exc: Exception,
) -> GitHubRequestOutcome:
    """Deliver a terminal observation when the body could not be read.

    The status line and headers were already received over the wire, so
    delivery is genuinely HTTP_RESPONSE_RECEIVED, not fabricated as
    definitely-not-sent; classification and any throttle metadata come from
    the headers alone, since the body (and any structured error it carries)
    is unavailable. This must run for every exit out of the response hook
    that isn't a normal decoded response, so a completed local attempt is
    never left indefinitely classified as in-flight in the governor.
    """
    header_credentials = tuple(value for key, value in response.request.headers.items() if key.lower() in ("authorization", "cookie"))
    credentials = header_credentials + tuple(part for value in header_credentials for part in value.split() if len(part) >= 4)
    # Keep the filtered wire identifier when an interrupted body is logged.
    metadata = base.metadata if _request_capture.get() is not None else response_metadata(response.headers)
    outcome = GitHubRequestOutcome(
        base.context,
        response.status_code,
        classify_response(response.status_code, metadata),
        base.provenance,
        DeliveryCertainty.HTTP_RESPONSE_RECEIVED,
        metadata,
        base.elapsed_ms,
        _redact_message(str(exc), credentials),
    )
    log_outcome(outcome, "body_read_failure")
    if observation_hook:
        observation_hook(outcome)
    return outcome


def finalize_response(
    response: httpx.Response,
    base: GitHubRequestOutcome,
    observation_hook: ObservationHook | None = None,
    event: str = "response",
) -> GitHubRequestOutcome:
    body: object = None
    try:
        body = response.json()
    except Exception:
        # Decoding is diagnostic-only and must never alter successful payload
        # delivery. No exception text is logged from this path.
        pass
    errors = body.get("errors") if isinstance(body, dict) else None
    raw_message = body.get("message", "") if isinstance(body, dict) else ""
    _access_response_detail(response, base, body, errors, str(raw_message))
    header_credentials = tuple(value for key, value in response.request.headers.items() if key.lower() in ("authorization", "cookie")) if isinstance(response, httpx.Response) else ()
    credentials = header_credentials + tuple(part for value in header_credentials for part in value.split() if len(part) >= 4)
    message, documentation = safe_error_details(response, credentials) if response.status_code >= 400 or errors else (None, None)
    outcome = GitHubRequestOutcome(base.context, response.status_code, classify_response(response.status_code, base.metadata, errors, str(raw_message)), base.provenance, base.delivery, base.metadata, base.elapsed_ms, message, documentation)
    log_outcome(outcome, event)
    if observation_hook:
        observation_hook(outcome)
    return outcome
