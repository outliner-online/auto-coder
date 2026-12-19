"""Controlled-I/O integration through the real invalidation scheduler and queue."""

import asyncio
import sqlite3
import threading
import time

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import CIWebhookDelivery
from auto_coder.util.gh_cache import create_controller_client
from auto_coder.webhook_server import process_github_payload
from tests.test_ci_commit_correlation_credentials import REPO, ReadProvider
from tests.test_ci_commit_correlation_credentials import wire as wire

B_HEAD = "b" * 40
C_HEAD = "c" * 40


@pytest.mark.parametrize("late", [False, True], ids=["already-due", "arrives-during-read"])
@pytest.mark.parametrize("watch", [False, True], ids=["numbered", "active-watch"])
def test_known_pr_is_queued_while_unrelated_residual_read_is_blocked(tmp_path, monkeypatch, wire, late, watch):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "events.sqlite3"))
    engine = AutomationEngine(create_controller_client(REPO, auth_provider=ReadProvider()), AutomationConfig())
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    c_entered, c_release = threading.Event(), threading.Event()
    original = httpx.HTTPTransport.handle_request
    replies_by_path = {f"/repos/{REPO}/commits/{head}/pulls": number for head, number in [(B_HEAD, 202), (C_HEAD, 203), ("a" * 40, 101)]}
    calls = []
    active = 0
    maximum = 0
    lock = threading.Lock()
    timer_reads = 0
    next_ci = engine.invalidations.seconds_until_next_ci

    def measured_timer(repository, **kwargs):
        nonlocal timer_reads
        timer_reads += 1
        return next_ci(repository, **kwargs)

    monkeypatch.setattr(engine.invalidations, "seconds_until_next_ci", measured_timer)

    def controlled(transport, request):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            calls.append(request.url.path)
        try:
            if request.url.path == f"/repos/{REPO}/commits/{B_HEAD}/pulls":
                entered.set()
                assert release.wait(10), "controlled residual was never released"
            elif request.url.path == f"/repos/{REPO}/commits/{C_HEAD}/pulls":
                c_entered.set()
                assert c_release.wait(10), "second controlled residual was never released"
            # Bind membership to the requested SHA, not residual claim order.
            # A may be enumerated between B and C without waking A twice.
            wire.replies.append((200, [{"number": replies_by_path[request.url.path]}], {}))
            return original(transport, request)
        finally:
            with lock:
                active -= 1
            exited.set()

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", controlled)
    started = time.time()
    engine.invalidations.accept_ci_delivery(CIWebhookDelivery(REPO, "B", "workflow_job", "completed", (), B_HEAD), now=started - 4)
    engine.invalidations.accept_ci_delivery(CIWebhookDelivery(REPO, "C", "workflow_job", "completed", (), C_HEAD), now=started - 3)
    if watch:
        engine.invalidations.ensure_ci_watch(REPO, 101, "a" * 40, now=started + 300)
    if not late:
        # Exercise B,A,C deterministically, rather than assuming how SQLite
        # orders A and C when their residual deadlines are equal.
        engine.invalidations.accept_ci_delivery(CIWebhookDelivery(REPO, "A", "workflow_run", "completed", () if watch else (101,), "a" * 40), now=started - 3.5)

    async def scenario():
        scheduler = asyncio.create_task(engine._invalidation_loop(REPO))
        # C's SHA-bound reply makes its queued candidate a settlement boundary.
        # Read committed state independently while residual work continues;
        # never access the producer's connection outside its lock.
        observer = sqlite3.connect(f"file:{tmp_path / 'events.sqlite3'}?mode=ro", uri=True, isolation_level=None)
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            if late:
                await process_github_payload(
                    "workflow_run",
                    {"action": "completed", "workflow_run": {"id": 998, "run_attempt": 2, "head_sha": "a" * 40, "pull_requests": [] if watch else [{"number": 101}]}},
                    engine,
                    REPO,
                    "A",
                )
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(engine.queue.get(), timeout=0.05)
            candidate = await asyncio.wait_for(engine.queue.get(), timeout=4 if late else 1)
            assert candidate.data["number"] == 101
            assert not release.is_set()
            assert calls == [f"/repos/{REPO}/commits/{B_HEAD}/pulls"]
            assert maximum == 1
            received = observer.execute("SELECT received_at FROM ci_webhook_deliveries WHERE delivery_id = 'A'").fetchone()[0]
            assert time.time() >= received + 2
            assert observer.execute("SELECT state FROM entity_invalidations WHERE entity_number = 101").fetchone() == ("queued",)
            assert observer.execute("SELECT count(*) FROM ci_delivery_targets WHERE pr_number IN (202, 203)").fetchone() == (0,)
            # C is already due too. It must neither launch a second reader nor
            # spin the known-work scheduler on its zero residual deadline.
            reads_before_wait = timer_reads
            await asyncio.sleep(0.05)
            assert timer_reads <= reads_before_wait + 2
            assert calls == [f"/repos/{REPO}/commits/{B_HEAD}/pulls"]
            release.set()
            assert await asyncio.to_thread(c_entered.wait, 2)
            assert (await asyncio.wait_for(engine.queue.get(), timeout=2)).data["number"] == 202
            assert not c_release.is_set()
            c_release.set()
            assert (await asyncio.wait_for(engine.queue.get(), timeout=3)).data["number"] == 203
            assert maximum == 1
            assert observer.execute("SELECT count(*) FROM ci_webhook_deliveries WHERE delivery_id IN ('B', 'C') AND correlation_pending = 1").fetchone() == (0,)
            assert observer.execute("SELECT delivery_id, pr_number FROM ci_delivery_targets WHERE delivery_id IN ('B', 'C') ORDER BY delivery_id").fetchall() == [("B", 202), ("C", 203)]
            expected_heads = [B_HEAD, "a" * 40, C_HEAD] if watch and not late else [B_HEAD, C_HEAD]
            assert calls[: len(expected_heads)] == [f"/repos/{REPO}/commits/{head}/pulls" for head in expected_heads]
        finally:
            release.set()
            c_release.set()
            scheduler.cancel()
            await asyncio.gather(scheduler, return_exceptions=True)
            assert await asyncio.to_thread(exited.wait, 2)
            observer.close()

    asyncio.run(scenario())


def test_scheduler_close_joins_the_reader_and_retains_unstarted_residual(tmp_path, monkeypatch, wire):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "events.sqlite3"))
    engine = AutomationEngine(create_controller_client(REPO, auth_provider=ReadProvider()), AutomationConfig())
    entered, release = threading.Event(), threading.Event()
    original = httpx.HTTPTransport.handle_request
    calls = []

    def controlled(transport, request):
        calls.append(request.url.path)
        entered.set()
        assert release.wait(10)
        return original(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", controlled)
    wire.replies.append((200, [{"number": 202}], {}))
    engine.invalidations.accept_ci_delivery(CIWebhookDelivery(REPO, "B", "workflow_job", "completed", (), B_HEAD), now=time.time() - 4)
    engine.invalidations.accept_ci_delivery(CIWebhookDelivery(REPO, "C", "workflow_job", "completed", (), C_HEAD), now=time.time() - 3)

    async def scenario():
        scheduler = asyncio.create_task(engine._invalidation_loop(REPO))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            scheduler.cancel()
            await asyncio.sleep(0.05)
            assert not scheduler.done()
            readers = [task for task in asyncio.all_tasks() if task.get_name() == "github-ci-correlations"]
            assert len(readers) == 1 and not readers[0].done()
            scheduler.cancel()  # repeated close must not detach the executor
            await asyncio.sleep(0.05)
            assert not scheduler.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(scheduler, timeout=3)
            assert calls == [f"/repos/{REPO}/commits/{B_HEAD}/pulls"]
            assert not [task for task in asyncio.all_tasks() if task.get_name() == "github-ci-correlations"]
            assert engine.invalidations._connection.execute("SELECT head_sha, state FROM ci_correlations").fetchall() == [(C_HEAD, "pending")]
            assert engine.invalidations._connection.execute("SELECT delivery_id FROM ci_webhook_deliveries WHERE correlation_pending = 1").fetchall() == [("C",)]
            assert engine.invalidations.claim(REPO).identity.number == 202
        finally:
            release.set()
            if not scheduler.done():
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)

    asyncio.run(scenario())


def test_close_after_durable_claim_returns_it_without_starting_a_read(tmp_path, monkeypatch, wire):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "events.sqlite3"))
    provider = ReadProvider()
    engine = AutomationEngine(create_controller_client(REPO, auth_provider=provider), AutomationConfig())
    claimed, release = threading.Event(), threading.Event()
    original = engine.invalidations.claim_ci_correlation
    engine.invalidations.accept_ci_delivery(CIWebhookDelivery(REPO, "B", "workflow_job", "completed", (), B_HEAD), now=time.time() - 3)

    def controlled_claim(repository):
        sha = original(repository)
        claimed.set()
        assert release.wait(10)
        return sha

    monkeypatch.setattr(engine.invalidations, "claim_ci_correlation", controlled_claim)

    async def scenario():
        scheduler = asyncio.create_task(engine._invalidation_loop(REPO))
        try:
            assert await asyncio.to_thread(claimed.wait, 2)
            scheduler.cancel()
            await asyncio.sleep(0.05)
            assert not scheduler.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(scheduler, timeout=3)
            assert wire.sent == []
            assert provider.selections == []
            assert engine.invalidations._connection.execute("SELECT state FROM ci_correlations").fetchone() == ("pending",)
            assert engine.invalidations._connection.execute("SELECT correlation_pending FROM ci_webhook_deliveries").fetchone() == (1,)
        finally:
            release.set()
            if not scheduler.done():
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)

    asyncio.run(scenario())
