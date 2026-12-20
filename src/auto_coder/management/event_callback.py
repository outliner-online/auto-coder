"""Signed MCP Events callbacks for the authorized management subscription service.

Each request has a fresh, directly pinned HTTPS connection. No ambient client,
cookie jar, proxy, bearer token, redirect handler or retry policy is involved.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import ssl
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from queue import Empty, Queue
from time import monotonic, time
from urllib.parse import urlsplit

import h11

MAX_EVENT_BYTES = 262144
MAX_ROTATION_SECONDS = 300
_TIMEOUT = 10.0
_MAX_RESPONSE_BYTES = 32768
_MAX_ECHO_BYTES = 4096
_CACHE_SECONDS = 60
_CACHE_SIZE = 256
_RESOLVERS = threading.BoundedSemaphore(16)
_ADDRESS = ipaddress.IPv4Address | ipaddress.IPv6Address
# Be conservative across Python versions, including transition mechanisms and
# special-purpose exceptions to ipaddress.is_global in the MCP Events guide.
_EXCLUDED = tuple(ipaddress.ip_network(network) for network in ("192.0.0.0/24", "192.88.99.0/24", "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20"))
_GLOBAL_V6 = ipaddress.IPv6Network("2000::/3")


class CallbackEndpointError(ValueError):
    """Only the fixed category is suitable for the JSON-RPC data.reason field."""

    code = -32015

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"CallbackEndpointError ({reason})")


@dataclass(frozen=True, repr=False)
class _Endpoint:
    host: str
    authority: str
    port: int
    path: str
    literal: _ADDRESS | None


def _public(address: _ADDRESS) -> _ADDRESS:
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id:
            raise CallbackEndpointError("forbidden_destination")
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address not in _GLOBAL_V6:
            raise CallbackEndpointError("forbidden_destination")
    if not address.is_global or address.is_multicast or address.is_reserved or any(address in block for block in _EXCLUDED):
        raise CallbackEndpointError("forbidden_destination")
    return address


def _endpoint(url: str) -> _Endpoint:
    # Check raw input before urlsplit can silently strip control characters.
    if not isinstance(url, str) or not re.fullmatch(r"[!-~]{1,8192}", url) or any(char in url for char in ("#", "\\")) or re.search(r"%(?![0-9A-Fa-f]{2})", url):
        raise CallbackEndpointError("invalid_url")
    try:
        target = urlsplit(url)
        host, port = target.hostname, target.port
    except ValueError:
        raise CallbackEndpointError("invalid_url") from None
    if target.scheme != "https" or not host or "@" in target.netloc or "%" in target.netloc or target.netloc.endswith(":") or port == 0:
        raise CallbackEndpointError("invalid_url")
    if "[" in target.netloc and not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", target.netloc):
        raise CallbackEndpointError("invalid_url")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        literal: _ADDRESS | None = None
        labels = host.removesuffix(".").split(".")
        if "[" in target.netloc or len(host) > 254 or len(labels) < 2 or labels[-1].isdigit() or not all(re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
            raise CallbackEndpointError("invalid_url")
        if labels[-1] in {"localhost", "local", "internal"} or labels[-2:] == ["home", "arpa"]:
            raise CallbackEndpointError("forbidden_destination")
    else:
        literal = _public(address)
    path = (target.path or "/") + ("?" + target.query if "?" in url else "")
    return _Endpoint(host, target.netloc, port or 443, path, literal)


def validate_callback_url(callback_url: str) -> None:
    """Check URL structure and any literal address without network activity."""
    _endpoint(callback_url)


def _key(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith("whsec_") or not 38 <= len(secret) <= 94:
        raise CallbackEndpointError("invalid_secret")
    encoded = secret[6:]
    try:
        key = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise CallbackEndpointError("invalid_secret") from None
    if not 24 <= len(key) <= 64 or base64.b64encode(key).decode("ascii") != encoded:
        raise CallbackEndpointError("invalid_secret")
    return key


def validate_signing_secret(secret: str) -> None:
    """Require the canonical Standard Webhooks key representation."""
    _key(secret)


def _identifier(value: object, reason: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,256}", value):
        raise CallbackEndpointError(reason)
    return value


def _event(event: Mapping[str, object]) -> tuple[str, bytes]:
    """Enforce one non-replay envelope. The publisher owns its payload schema."""
    try:
        if not isinstance(event, Mapping):
            raise ValueError
        record = dict(event)
        if set(record) != {"eventId", "name", "timestamp", "data", "cursor"} or record["cursor"] is not None or not isinstance(record["data"], dict):
            raise ValueError
        message = _identifier(record["eventId"], "invalid_event")
        _identifier(record["name"], "invalid_event")
        timestamp = record["timestamp"]
        if not isinstance(timestamp, str) or datetime.fromisoformat(timestamp).utcoffset() is None:
            raise ValueError
        body = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(body) > MAX_EVENT_BYTES:
            raise ValueError
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise CallbackEndpointError("invalid_event") from None
    return message, body


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise CallbackEndpointError("timeout")
    return remaining


def _destinations(target: _Endpoint, deadline: float) -> tuple[_ADDRESS, ...]:
    if target.literal is not None:
        return (target.literal,)

    # getaddrinfo has no timeout. Bound both the caller's wait and the total
    # number of stalled lookups. Resolver threads can never dial a destination.
    answers: Queue[tuple[_ADDRESS, ...] | str] = Queue(maxsize=1)

    def resolve() -> None:
        try:
            rows = socket.getaddrinfo(target.host, target.port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
            if not rows or len(rows) > 64:
                raise CallbackEndpointError("resolution_failed")
            if any(family not in (socket.AF_INET, socket.AF_INET6) or (len(address) == 4 and address[3]) for family, _, _, _, address in rows):
                raise CallbackEndpointError("forbidden_destination")
            addresses = tuple(dict.fromkeys(_public(ipaddress.ip_address(row[4][0])) for row in rows))
            answers.put(addresses)
        except CallbackEndpointError as exc:
            answers.put(exc.reason)
        except TimeoutError:
            answers.put("timeout")
        except Exception:
            answers.put("resolution_failed")
        finally:
            _RESOLVERS.release()

    if not _RESOLVERS.acquire(blocking=False):
        raise CallbackEndpointError("resolution_failed")
    try:
        threading.Thread(target=resolve, daemon=True).start()
    except RuntimeError:
        _RESOLVERS.release()
        raise CallbackEndpointError("resolution_failed") from None
    try:
        result = answers.get(timeout=min(3.0, _remaining(deadline)))
    except Empty:
        raise CallbackEndpointError("timeout") from None
    if isinstance(result, str):
        raise CallbackEndpointError(result)
    return result


def _connect(target: _Endpoint, deadline: float) -> socket.socket:
    # Validate the whole answer set before opening the first socket. No
    # hostname is passed to connect(), including when trying another address.
    reason = "connection_failed"
    for address in _destinations(target, deadline):
        peer = socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET, socket.SOCK_STREAM)
        try:
            peer.settimeout(min(3.0, _remaining(deadline)))
            peer.connect((str(address), target.port))
            connected = peer.getpeername()
            if ipaddress.ip_address(connected[0]) != address or connected[1] != target.port:
                raise CallbackEndpointError("forbidden_destination")
            return peer
        except TimeoutError:
            peer.close()
            reason = "timeout"
        except OSError:
            peer.close()
        except BaseException:
            peer.close()
            raise
    raise CallbackEndpointError(reason)


def _signature(key: bytes, signed: bytes) -> str:
    return "v1," + base64.b64encode(hmac.digest(key, signed, hashlib.sha256)).decode("ascii")


def _response(connection: h11.Connection, stream: ssl.SSLSocket, deadline: float, verification: bool) -> tuple[int, bytes]:
    remaining = _MAX_RESPONSE_BYTES
    status = 0
    body = bytearray()
    while True:
        if (event := connection.next_event()) is h11.NEED_DATA:
            if remaining <= 0:
                raise CallbackEndpointError("response_too_large")
            stream.settimeout(_remaining(deadline))
            chunk = stream.recv(min(4096, remaining))
            remaining -= len(chunk)
            connection.receive_data(chunk)
        elif isinstance(event, h11.Response):
            status = event.status_code
            if 300 <= status < 400:
                raise CallbackEndpointError("redirect")
            # Only verification needs a body. Never delay or reinterpret a
            # delivery acknowledgement or a terminal 410/413 for its content.
            if not verification or not 200 <= status < 300:
                return status, b""
            if any(name == b"content-length" and int(value) > _MAX_ECHO_BYTES for name, value in event.headers):
                raise CallbackEndpointError("response_too_large")
        elif isinstance(event, h11.Data):
            if len(body) + len(event.data) > _MAX_ECHO_BYTES:
                raise CallbackEndpointError("response_too_large")
            body.extend(event.data)
        elif isinstance(event, h11.EndOfMessage):
            return status, bytes(body)
        elif not isinstance(event, h11.InformationalResponse):
            raise CallbackEndpointError("invalid_response")


def _authorize(before_send: Callable[[], bool] | None) -> None:
    if before_send is None:
        return
    try:
        if before_send() is True:
            return
    except Exception:
        pass
    raise CallbackEndpointError("authorization_failed")


def _check_echo(response: bytes, challenge: str) -> None:
    try:
        pairs = json.loads(response.decode("utf-8"), object_pairs_hook=list)
        if isinstance(pairs, list) and len(pairs) == 1 and isinstance(pairs[0], tuple) and pairs[0][0] == "challenge":
            echoed = pairs[0][1]
            if isinstance(echoed, str) and echoed.isascii() and hmac.compare_digest(echoed, challenge):
                return
    except (ValueError, RecursionError):
        pass
    raise CallbackEndpointError("challenge_failed")


class WebhookTransport:
    """One verification exchange or one event attempt, without delivery authority."""

    def __init__(self, clock: Callable[[], float] = time) -> None:
        self._clock = clock
        self._verified: dict[bytes, tuple[bytes, float]] = {}
        self._lock = threading.Lock()

    def verify(self, callback_url: str, secret: str, subscription_id: str, *, principal: str = "") -> None:
        """Prove endpoint possession before activation. Empty principal disables caching."""
        target = _endpoint(callback_url)
        key = _key(secret)
        _identifier(subscription_id, "invalid_subscription")
        if principal:
            identity = hashlib.sha256(json.dumps([principal, callback_url, subscription_id]).encode()).digest()
            fingerprint = hashlib.sha256(key).digest()
            with self._lock:
                previous = self._verified.get(identity)
                if previous and previous[1] > monotonic() and hmac.compare_digest(previous[0], fingerprint):
                    return
        deadline = monotonic() + _TIMEOUT
        challenge = secrets.token_urlsafe(32)
        message = "msg_verification_" + secrets.token_urlsafe(24)
        body = json.dumps({"type": "verification", "challenge": challenge}, separators=(",", ":")).encode("ascii")
        status, response = self._post(target, key, subscription_id, message, body, deadline, verification=True)
        if not 200 <= status < 300:
            raise CallbackEndpointError("challenge_failed")
        _check_echo(response, challenge)
        _remaining(deadline)
        if principal:
            with self._lock:
                if identity not in self._verified and len(self._verified) >= _CACHE_SIZE:
                    self._verified.pop(next(iter(self._verified)))
                self._verified[identity] = (fingerprint, monotonic() + _CACHE_SECONDS)

    def deliver(
        self,
        callback_url: str,
        secret: str,
        subscription_id: str,
        event: Mapping[str, object],
        *,
        previous_secret: str | None = None,
        previous_until: float | None = None,
        before_send: Callable[[], bool] | None = None,
    ) -> int:
        """Send one event for an already verified subscription and return its HTTP status."""
        target = _endpoint(callback_url)
        key = _key(secret)
        _identifier(subscription_id, "invalid_subscription")
        message, body = _event(event)
        rotation = None
        if previous_secret is not None or previous_until is not None:
            if previous_secret is None or previous_until is None or type(previous_until) not in (int, float) or not 0 < previous_until <= self._clock() + MAX_ROTATION_SECONDS:
                raise CallbackEndpointError("invalid_rotation")
            rotation = (_key(previous_secret), previous_until)
        status, _ = self._post(target, key, subscription_id, message, body, monotonic() + _TIMEOUT, verification=False, rotation=rotation, before_send=before_send)
        return status

    def _post(
        self,
        target: _Endpoint,
        key: bytes,
        subscription_id: str,
        message: str,
        body: bytes,
        deadline: float,
        *,
        verification: bool,
        rotation: tuple[bytes, float] | None = None,
        before_send: Callable[[], bool] | None = None,
    ) -> tuple[int, bytes]:
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            with _connect(target, deadline) as peer:
                peer.settimeout(_remaining(deadline))
                with context.wrap_socket(peer, server_hostname=target.host) as stream:
                    _authorize(before_send)
                    now = self._clock()
                    timestamp = str(int(now))
                    signed = f"{message}.{timestamp}.".encode("ascii") + body
                    signatures = _signature(key, signed)
                    if rotation is not None and now < rotation[1] <= now + MAX_ROTATION_SECONDS and not hmac.compare_digest(rotation[0], key):
                        signatures += " " + _signature(rotation[0], signed)
                    headers = {
                        "Host": target.authority,
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body)),
                        "Connection": "close",
                        "webhook-id": message,
                        "webhook-timestamp": timestamp,
                        "webhook-signature": signatures,
                        "X-MCP-Subscription-Id": subscription_id,
                    }
                    connection = h11.Connection(h11.CLIENT, max_incomplete_event_size=_MAX_RESPONSE_BYTES)
                    request = h11.Request(method="POST", target=target.path, headers=list(headers.items()))
                    for event in (request, h11.Data(data=body), h11.EndOfMessage()):
                        data = memoryview(connection.send(event) or b"")
                        while data:
                            stream.settimeout(_remaining(deadline))
                            written = stream.send(data)
                            if not written:
                                raise CallbackEndpointError("connection_failed")
                            data = data[written:]
                    return _response(connection, stream, deadline, verification)
        except CallbackEndpointError:
            raise
        except TimeoutError:
            raise CallbackEndpointError("timeout") from None
        except ssl.SSLError:
            raise CallbackEndpointError("tls_failed") from None
        except (ValueError, h11.ProtocolError):
            raise CallbackEndpointError("invalid_response") from None
        except OSError:
            raise CallbackEndpointError("connection_failed") from None
