"""Read worker CI decisions only during subscription setup or active delivery."""

from __future__ import annotations

import hashlib
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import Iterator

from auto_coder.ci_ready import ReadyEvent, ReadyPage, ReadyUnavailable
from auto_coder.ci_ready_protocol import MAX_PAGE, ReadyQuery

from .worker_network_client import WorkerEndpointConfig, WorkerNetworkClient


class _Lane:
    """Serialize each target independently of its lifecycle and diagnostic traffic."""

    def __init__(self) -> None:
        self._waiting = threading.BoundedSemaphore(4)
        self._active = threading.Lock()
        self._credits = 8.0
        self._updated = time.monotonic()

    @contextmanager
    def acquire(self) -> Iterator[None]:
        cutoff = time.monotonic() + 1.5
        if not self._waiting.acquire(blocking=False):
            raise ReadyUnavailable()
        try:
            if not self._active.acquire(timeout=1.5):
                raise ReadyUnavailable()
            try:
                # Three signed requests per turn. At four turns/second plus
                # eight burst turns at most 1,464 nonces live for 120 seconds.
                now = time.monotonic()
                credits = min(8.0, self._credits + (now - self._updated) * 4)
                if credits < 1:
                    pause = (1 - credits) / 4
                    if now + pause > cutoff:
                        raise ReadyUnavailable()
                    time.sleep(pause)
                    credits += (time.monotonic() - now) * 4
                self._updated = time.monotonic()
                self._credits = min(credits, 8.0) - 1
                yield
            finally:
                self._active.release()
        finally:
            self._waiting.release()


_lanes_lock = threading.Lock()
_lanes: dict[str, _Lane] = {}


class CIReadyRelay:
    """Target-keyed, synchronous delivery reads. Construction sends no traffic."""

    def __init__(self, target_id: str) -> None:
        self.target_id = target_id

    def watermark(self) -> ReadyPage:
        return self._page(ReadyQuery("watermark"))

    def read(self, source_id: str, after: int, limit: int = MAX_PAGE, *, wait_ms: int = 0) -> ReadyPage:
        """The last returned sequence is the commit point, not the page watermark."""
        return self._page(ReadyQuery("read", source_id, after, limit, wait_ms))

    def current(self, source_id: str, event: ReadyEvent) -> bool:
        result = self._request(ReadyQuery("current", source_id, event=event))
        if type(result) is not bool:
            raise ReadyUnavailable()
        return result

    def _page(self, query: ReadyQuery) -> ReadyPage:
        result = self._request(query)
        if not isinstance(result, ReadyPage):
            raise ReadyUnavailable()
        return result

    def _request(self, query: ReadyQuery) -> ReadyPage | bool:
        try:
            deadline = time.monotonic() + 5
            target_id = self.target_id
            config = WorkerEndpointConfig.environment(target_id)
            if config.target_id != target_id:
                raise ReadyUnavailable()
            if query.operation != "watermark":
                query.path(config.repository)  # reject malformed requests before connecting
            with _lanes_lock:
                if target_id not in _lanes:
                    _lanes[target_id] = _Lane()
                lane = _lanes[target_id]
            with lane.acquire():
                # Never share mutable process identities with an operation or
                # another delivery. Bind again after even an empty response.
                client = WorkerNetworkClient(config)
                bind = ReadyQuery("bind")
                before = client.ready_operation(bind, deadline=deadline)
                scoped = hashlib.sha256(f"{config.binding_digest}\n{before.source_id}".encode()).hexdigest()[:32]
                if query.operation != "watermark" and query.source_id != scoped:
                    raise ReadyUnavailable()
                bound = replace(query, source_id=before.source_id)
                result = client.ready_operation(bound, deadline=deadline).result
                # If an event could authorize a send, the final identity check
                # also catches invalidation during the first response.
                if result is True:
                    result = client.ready_operation(bound, deadline=deadline).result
                elif client.ready_operation(bind, deadline=deadline) != before:
                    raise ReadyUnavailable()
                if result is None or WorkerEndpointConfig.environment(target_id) != config or time.monotonic() > deadline:
                    raise ReadyUnavailable()
                return replace(result, source_id=scoped) if isinstance(result, ReadyPage) else result
        except Exception:
            # Propagate no registry, credential, worker or transport details.
            raise ReadyUnavailable("worker CI readiness unavailable") from None
