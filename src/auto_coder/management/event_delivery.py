"""Bounded delivery of worker-confirmed PR events. Never initiates a worker operation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Protocol

from auto_coder.ci_ready import ReadyEvent, ReadyPage, ReadyUnavailable, SpecificationEvent

from .event_callback import CallbackEndpointError, WebhookTransport
from .event_subscription_store import Subscription, SubscriptionStore
from .event_subscriptions import EVENT_NAME, SubscriptionService
from .mcp_runtime_tools import ManagementRuntime
from .oauth_grants import Unavailable

_LOG = logging.getLogger(__name__)
_BACKOFF = (5, 30, 120, 600)
_LEASE = 90
_TTL = 3600
_PAGE = 32
_LIMIT = 256


class DecisionView(Protocol):
    def watermark(self) -> ReadyPage: ...
    def read(self, source_id: str, after: int, limit: int) -> ReadyPage: ...
    def current(self, source_id: str, event: ReadyEvent) -> bool: ...


@dataclass(frozen=True)
class Claim:
    activation: str
    event: ReadyEvent
    nonce: str
    attempt: int


def _binding(sub: Subscription) -> tuple[str, str]:
    return sub.subscription_id, sub.activation_id


def _matches(sub: Subscription, event: ReadyEvent) -> bool:
    if event.repository != sub.repository:
        return False
    if not isinstance(event, SpecificationEvent):
        return sub.pr_number in (None, event.pr_number)
    # A product PR filter cannot authorize the same number in another repo.
    # A CI subscription alone never grants access to a specification pair.
    if sub.pr_number is not None:
        return False
    try:
        grants = json.loads(os.environ.get("AUTO_CODER_SPEC_PR_EVENTS", "[]"))
    except (ValueError, RecursionError):
        return False
    expected = [sub.subscription_id, sub.activation_id, sub.target_id, sub.repository, event.specification_repository]
    return isinstance(grants, list) and [row for row in grants if isinstance(row, list) and row[:1] == [sub.subscription_id]] == [expected]


def envelope(event: ReadyEvent) -> dict[str, object]:
    data: dict[str, object] = {"repository": event.repository, "pr_number": event.pr_number, "head_sha": event.head_sha}
    if isinstance(event, SpecificationEvent):
        data.update(kind=event.kind, specification_repository=event.specification_repository, issues=list(event.issues))
    return {
        "eventId": event.event_id,
        "name": EVENT_NAME,
        "timestamp": event.occurred_at,
        "cursor": None,
        "data": data,
    }


class DeliveryQueue:
    """The cursor and pending inserts commit together. No transaction spans external I/O."""

    def __init__(self, store: SubscriptionStore, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.clock = clock
        with store.connection(write=True) as db:
            db.execute("""
            CREATE TABLE IF NOT EXISTS ci_event_progress(
                subscription TEXT NOT NULL, activation TEXT NOT NULL, origin TEXT NOT NULL, position INTEGER NOT NULL,
                PRIMARY KEY(subscription,activation))""")
            db.execute("""
            CREATE TABLE IF NOT EXISTS ci_event_pending(
                subscription TEXT NOT NULL, activation TEXT NOT NULL, seq INTEGER NOT NULL,
                event TEXT NOT NULL, occurred TEXT NOT NULL, repo TEXT NOT NULL, pr INTEGER NOT NULL, sha TEXT NOT NULL,
                attempts INTEGER NOT NULL, due REAL NOT NULL, deadline REAL NOT NULL, lease TEXT,
                PRIMARY KEY(subscription,activation,seq), UNIQUE(subscription,activation,event));
            """)

            if "specification" not in {row["name"] for row in db.execute("PRAGMA table_info(ci_event_pending)")}:
                db.execute("ALTER TABLE ci_event_pending ADD COLUMN specification TEXT")

            # Subscription removal and terminal HTTP 410 clear all local
            # delivery facts in the same transaction as the signing key.
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS ci_event_removal AFTER UPDATE OF record ON subscriptions
                WHEN NEW.record IS NULL
                BEGIN
                  DELETE FROM ci_event_progress WHERE subscription=NEW.id;
                  DELETE FROM ci_event_pending WHERE subscription=NEW.id;
                END
            """)

    def _live(self, db: sqlite3.Connection, sub: Subscription) -> bool:
        return db.execute("SELECT 1 FROM subscriptions WHERE id=? AND revision=? AND expires>? AND target=?", (sub.subscription_id, sub.revision, self.clock(), sub.target_id)).fetchone() is not None

    @staticmethod
    def position(db: sqlite3.Connection, sub: Subscription) -> tuple[str, int]:
        source, initial = sub.watermark.split(":")
        if not re.fullmatch("[0-9a-f]{32}", source) or not re.fullmatch("0|[1-9][0-9]{0,18}", initial):
            raise ReadyUnavailable()
        row = db.execute("SELECT origin, position FROM ci_event_progress WHERE subscription=? AND activation=?", _binding(sub)).fetchone()
        if row is None:
            return source, int(initial)
        if row["origin"] != sub.watermark or row["position"] < int(initial):
            raise ReadyUnavailable()
        return source, row["position"]

    def ingest(self, sub: Subscription, relay: DecisionView) -> None:
        with self.store.connection() as db:
            if not self._live(db, sub):
                return
            source, after = self.position(db, sub)
            count = db.execute("SELECT COUNT(*) FROM ci_event_pending WHERE subscription=? AND activation=?", _binding(sub)).fetchone()[0]
        limit = min(_PAGE, _LIMIT - count)
        if limit <= 0:
            return
        page = relay.read(source, after, limit)
        if page.source_id != source or page.watermark < after or len(page.events) != min(limit, page.watermark - after):
            raise ReadyUnavailable()
        if not page.events:
            return
        now = self.clock()
        with self.store.connection(write=True) as db:
            if not self._live(db, sub):
                return
            if self.position(db, sub) != (source, after):
                return
            for table in ("ci_event_progress", "ci_event_pending"):
                db.execute(f"DELETE FROM {table} WHERE subscription=? AND activation<>?", _binding(sub))
            for seq, event in enumerate(page.events, after + 1):
                if event.sequence != seq or event.repository != sub.repository:
                    raise ReadyUnavailable()
                if not _matches(sub, event):
                    continue
                spec = json.dumps([event.kind, event.specification_repository, event.issues]) if isinstance(event, SpecificationEvent) else None
                db.execute("INSERT INTO ci_event_pending VALUES(?,?,?,?,?,?,?,?,0,?,?,NULL,?)", (*_binding(sub), seq, event.event_id, event.occurred_at, event.repository, event.pr_number, event.head_sha, now, now + _TTL, spec))
            db.execute("INSERT OR REPLACE INTO ci_event_progress VALUES(?,?,?,?)", (*_binding(sub), sub.watermark, page.events[-1].sequence))

    def claim(self, sub: Subscription) -> Claim | None:
        with self.store.connection(write=True) as db:
            if not self._live(db, sub):
                return None
            now = self.clock()
            db.execute("DELETE FROM ci_event_pending WHERE subscription=? AND activation=? AND due<=? AND (deadline<=? OR attempts>?)", (*_binding(sub), now, now, len(_BACKOFF)))
            row = db.execute("SELECT * FROM ci_event_pending WHERE subscription=? AND activation=? AND due<=? ORDER BY due,seq LIMIT 1", (*_binding(sub), now)).fetchone()
            if row is None:
                return None
            event = ReadyEvent(row["seq"], row["event"], row["occurred"], row["repo"], row["pr"], row["sha"])
            if row["specification"] is not None:
                kind, repository, issues = json.loads(row["specification"])
                event = SpecificationEvent(event.sequence, event.event_id, event.occurred_at, event.repository, event.pr_number, event.head_sha, kind, repository, tuple(issues))
            nonce = secrets.token_hex(16)
            db.execute("UPDATE ci_event_pending SET lease=?, due=?,attempts=attempts+1 WHERE subscription=? AND activation=? AND seq=?", (nonce, now + _LEASE, *_binding(sub), event.sequence))
            return Claim(sub.activation_id, event, nonce, row["attempts"] + 1)

    def held(self, sub: Subscription, claim: Claim) -> bool:
        with self.store.connection() as db:
            now = self.clock()
            return self._live(db, sub) and db.execute("SELECT 1 FROM ci_event_pending WHERE subscription=? AND activation=? AND seq=? AND lease=? AND due>? AND deadline>?", (*_binding(sub), claim.event.sequence, claim.nonce, now + 10, now)).fetchone() is not None

    def settle(self, sub: Subscription, claim: Claim, result: str) -> None:
        key = (*_binding(sub), claim.event.sequence, claim.nonce)
        with self.store.connection(write=True) as db:
            if result == "postpone":
                db.execute("UPDATE ci_event_pending SET due=?,lease=NULL,attempts=attempts-1 WHERE subscription=? AND activation=? AND seq=? AND lease=?", (self.clock() + 15, *key))
            elif result == "retry" and claim.attempt <= len(_BACKOFF):
                db.execute("UPDATE ci_event_pending SET due=?,lease=NULL WHERE subscription=? AND activation=? AND seq=? AND lease=?", (self.clock() + _BACKOFF[claim.attempt - 1], *key))
            else:
                db.execute("DELETE FROM ci_event_pending WHERE subscription=? AND activation=? AND seq=? AND lease=?", key)


class EventDelivery:
    """Read the private decision stream only for active subscriptions."""

    def __init__(self, queue: DeliveryQueue, service: SubscriptionService, transport: WebhookTransport, relay: Callable[[str], DecisionView], *, targets: tuple[str, ...] | None = None) -> None:
        self.queue = queue
        self.service = service
        self.transport = transport
        self.relay = relay
        self.targets = service.targets() if targets is None else targets
        self.stopped = threading.Event()
        self.tasks: list[asyncio.Task[None]] = []

    def _send(self, sub: Subscription, claim: Claim, view: DecisionView) -> str:
        event = claim.event
        source = sub.watermark.split(":")[0]

        def eligible() -> bool:
            return not self.stopped.is_set() and sub.activation_id == claim.activation and _matches(sub, event) and view.current(source, event) is True

        if not eligible():
            return "postpone"
        token = self.service.authorize(sub.subscription_id, sub.revision)
        if token is None or _binding(token) != _binding(sub) or token.target_id != sub.target_id or token.repository != sub.repository or token.watermark != sub.watermark or token.pr_number != sub.pr_number:
            return "postpone"

        def before_send() -> bool:
            if not eligible():
                return False
            current = self.service.authorize(sub.subscription_id, sub.revision)
            return current is not None and current == token and _matches(sub, event) and self.queue.held(sub, claim) and not self.stopped.is_set()

        try:
            status = self.transport.deliver(token.callback_url, token.secret, sub.subscription_id, envelope(event), previous_secret=token.previous_secret, previous_until=token.previous_until, before_send=before_send)
        except CallbackEndpointError as exc:
            if exc.reason == "authorization_failed":
                return "postpone"
            if exc.reason in {"invalid_url", "invalid_secret", "invalid_event", "invalid_subscription", "forbidden_destination", "redirect"}:
                return "rejected"
            return "retry"
        if 200 <= status < 300:
            return "acknowledged"
        if status == 410:
            self.service.remove_if_current(sub.subscription_id, sub.revision)
        if status in (408, 425, 429) or 500 <= status < 600:
            return "retry"
        return "rejected"

    def step(self, sub: Subscription) -> None:
        if self.stopped.is_set() or not self.service.may_read_decisions(sub):
            return
        view = self.relay(sub.target_id)
        try:
            self.queue.ingest(sub, view)
        except ReadyUnavailable:
            # A page cannot advance progress. A pending delivery still requires
            # independent currentness proof against its original source.
            pass
        claim = self.queue.claim(sub)
        if claim is None:
            return
        try:
            outcome = self._send(sub, claim, view)
        except (ReadyUnavailable, Unavailable):
            outcome = "postpone"
        except Exception:
            # A failed process or unknown send must not be treated as an ack.
            outcome = "retry"
        if outcome == "retry" and claim.attempt > len(_BACKOFF):
            outcome = "exhausted"
        self.queue.settle(sub, claim, outcome)
        kind = claim.event.kind if isinstance(claim.event, SpecificationEvent) else EVENT_NAME
        _LOG.info("PR event delivery %s kind=%s event=%s attempt=%d", outcome, kind, claim.event.event_id, claim.attempt)

    async def _run_target(self, target: str) -> None:
        # Neither the MCP request executor nor another target's pool is used
        # for potentially slow outbound TLS or authority lookups.
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(max_workers=5, thread_name_prefix="ci-event")
        pending: dict[str, asyncio.Future[None]] = {}
        cursor = ""
        try:
            while not self.stopped.is_set():
                for key, work in list(pending.items()):
                    if work.done():
                        del pending[key]
                        if work.exception() is not None:
                            _LOG.warning("PR event delivery unavailable")
                slots = 4 - len(pending)
                if slots:
                    try:
                        subs = await loop.run_in_executor(pool, partial(self.service.active, target, after=cursor, limit=slots))
                        cursor = subs[-1].subscription_id if len(subs) == slots else ""
                        for sub in subs:
                            if sub.activation_id not in pending:
                                pending[sub.activation_id] = loop.run_in_executor(pool, self.step, sub)
                    except Exception:
                        _LOG.warning("PR event subscriptions unavailable")
                await asyncio.sleep(2)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            await asyncio.gather(*pending.values(), return_exceptions=True)

    def start(self) -> None:
        if self.tasks:
            return
        self.stopped.clear()
        self.tasks = [asyncio.create_task(self._run_target(t)) for t in self.targets]

    async def stop(self) -> None:
        self.stopped.set()
        for job in self.tasks:
            job.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()


def configured_delivery(runtime: ManagementRuntime) -> EventDelivery | None:
    """Opt in by exact management alias. Never probe workers for discovery."""
    targets = frozenset(t.strip() for t in os.getenv("AUTO_CODER_CI_READY_TARGETS", "").split(",") if t.strip())
    if not targets:
        return None
    from .ci_ready_relay import CIReadyRelay
    from .worker_network_client import WorkerEndpointConfig

    relays = {t: CIReadyRelay(t) for t in targets if t in runtime.clients}
    if not relays:
        return None

    def available(target: str) -> bool:
        return target in relays and runtime.clients[target].config == WorkerEndpointConfig.environment(target)

    def watermark(target: str) -> str:
        page = relays[target].watermark()
        return f"{page.source_id}:{page.watermark}"

    transport = WebhookTransport(clock=runtime.grants.clock)
    try:
        service = SubscriptionService(runtime, transport, watermark, available)
        queue = DeliveryQueue(service.store, service.clock)
    except Unavailable:
        _LOG.warning("PR event storage unavailable")
        return None
    return EventDelivery(queue, service, transport, relays.__getitem__, targets=tuple(relays))
