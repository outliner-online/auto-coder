"""Controlled HTTPS receiver for management event subscriptions and deliveries.

Only the test routes a public numeric dial to a local TLS listener. The receiver
checks the actual HTTP body with cryptography, independent of the stdlib sender.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import secrets
import socket
import ssl
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from auto_coder.management import event_callback

PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:4700:4700::1111"
_HOST = "callback.example.net"


@dataclass(frozen=True, repr=False)
class ReceivedWebhook:
    path: str
    headers: dict[str, str]
    body: bytes

    @property
    def payload(self) -> dict[str, object]:
        return json.loads(self.body)

    def signed_by(self, secret: str) -> bool:
        for token in self.headers["webhook-signature"].split(" "):
            scheme, _, encoded = token.partition(",")
            if scheme != "v1":
                continue
            verifier = hmac.HMAC(base64.b64decode(secret.removeprefix("whsec_")), hashes.SHA256())
            verifier.update(self.headers["webhook-id"].encode())
            verifier.update(b".")
            verifier.update(self.headers["webhook-timestamp"].encode())
            verifier.update(b".")
            verifier.update(self.body)
            try:
                verifier.verify(base64.b64decode(encoded, validate=True))
                return True
            except (ValueError, InvalidSignature):
                continue
        return False


class EventReceiver:
    def __init__(self) -> None:
        self.secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
        self.keys = (self.secret,)
        self.url = f"https://{_HOST}/events/private-token?tag=one%2Ftwo"
        self.status = 200
        self.requests: list[ReceivedWebhook] = []
        self.attempts: list[tuple[str, int]] = []
        self.lookups: list[tuple[str, int]] = []
        self.sni: list[str | None] = []
        self.addresses = (PUBLIC_V4,)
        self.reported_peer: str | None = None
        self.respond: Callable[[ReceivedWebhook], bytes] | None = None
        self._challenges: set[str] = set()
        self._lock = threading.Lock()

    @property
    def verifications(self) -> list[ReceivedWebhook]:
        return [record for record in self.requests if record.payload.get("type") == "verification"]

    @property
    def events(self) -> list[ReceivedWebhook]:
        return [record for record in self.requests if "eventId" in record.payload]

    def lookup(self, host, port, **_):
        self.lookups.append((host, port))
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port)) for ip in self.addresses]

    def handler(self) -> type[BaseHTTPRequestHandler]:
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                observed = ReceivedWebhook(self.path, {name.lower(): value for name, value in self.headers.items()}, self.rfile.read(int(self.headers["Content-Length"])))
                with receiver._lock:
                    receiver.requests.append(observed)
                if not self.headers.get("X-MCP-Subscription-Id") or self.headers.get("Content-Type") != "application/json" or not any(observed.signed_by(key) for key in receiver.keys):
                    self.send_error(401)
                    return
                data = observed.payload
                body = b""
                if data.get("type") == "verification":
                    challenge = data["challenge"]
                    with receiver._lock:
                        if not isinstance(challenge, str) or challenge in receiver._challenges:
                            self.send_error(400)
                            return
                        receiver._challenges.add(challenge)
                    body = json.dumps({"challenge": challenge}).encode()
                elif data.get("eventId") != self.headers["webhook-id"]:
                    self.send_error(400)
                    return
                if receiver.respond is not None:
                    self.wfile.write(receiver.respond(observed))
                    return
                self.send_response(receiver.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        return Handler


def _certificate(directory: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _HOST)])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(_HOST), x509.IPAddress(ipaddress.ip_address(PUBLIC_V4)), x509.IPAddress(ipaddress.ip_address(PUBLIC_V6))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "event-receiver.crt"
    key_path = directory / "event-receiver.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


@pytest.fixture
def event_receiver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[EventReceiver]:
    receiver = EventReceiver()
    cert, key = _certificate(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.set_servername_callback(lambda sock, name, context: receiver.sni.append(name))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    with ThreadingHTTPServer(("127.0.0.1", 0), receiver.handler()) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        class LocalRoute(socket.socket):
            def __init__(self, family, kind):
                self.expected = socket.AF_INET6 if family == socket.AF_INET6 else socket.AF_INET
                super().__init__(socket.AF_INET, kind)

            def connect(self, address):
                receiver.attempts.append(address)
                assert address[0] in (PUBLIC_V4, PUBLIC_V6)
                assert self.expected == (socket.AF_INET6 if address[0] == PUBLIC_V6 else socket.AF_INET)
                self._destination = address
                super().connect(server.server_address)

            def getpeername(self):
                if receiver.reported_peer:
                    return receiver.reported_peer, self._destination[1]
                return self._destination

        # Keep unrelated OAuth, MCP and worker traffic on their own transports.
        routed = SimpleNamespace(socket=LocalRoute, getaddrinfo=receiver.lookup, AF_INET=socket.AF_INET, AF_INET6=socket.AF_INET6, SOCK_STREAM=socket.SOCK_STREAM, IPPROTO_TCP=socket.IPPROTO_TCP)
        monkeypatch.setattr(event_callback, "socket", routed)
        try:
            yield receiver
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
