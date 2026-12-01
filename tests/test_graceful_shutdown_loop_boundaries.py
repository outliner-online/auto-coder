"""Graceful draining cannot re-enter idle waits after owned work settles."""

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine, EngineLifecycle
from auto_coder.entity_invalidation import EntityIdentity

pytestmark = pytest.mark.usefixtures("_use_real_sleep")


async def _drain_after_owned_callback(engine, loop_task, entered, release):
    """Observe graceful completion before any failure-only cancellation cleanup."""
    drain = None
    try:
        assert await asyncio.to_thread(entered.wait, 5), "Owned callback did not start"
        assert engine.request_graceful_shutdown("SIGTERM")
        drain = asyncio.create_task(engine._complete_graceful_drain([loop_task]))
        # Let the production drain issue its one cancellation while the callback
        # is still owned. Releasing it before this would miss cancellation reuse.
        await asyncio.sleep(0)
        assert not drain.done()
        release.set()
        done, _ = await asyncio.wait({drain}, timeout=2)
        assert drain in done, "Graceful drain retained an idle loop after its owned callback returned"
        await drain
        assert loop_task.done()
        assert engine.lifecycle is EngineLifecycle.STOPPED
    finally:
        release.set()
        # A failing oracle must still clean up its real executor and asyncio
        # tasks. These extra cancellations cannot make the assertion above pass.
        cleanup = [loop_task] + ([drain] if drain is not None else [])
        for task in cleanup:
            if not task.done():
                task.cancel()
        await asyncio.gather(*cleanup, return_exceptions=True)


def test_worker_empty_authoritative_result_does_not_wait_for_another_candidate(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    engine = AutomationEngine(MagicMock(), AutomationConfig())
    entered = threading.Event()
    release = threading.Event()
    prepared = []

    def prepare_closed_issue(repo_name, issue_number):
        entered.set()
        assert release.wait(10)
        prepared.append((repo_name, issue_number))
        return None, False

    monkeypatch.setattr(engine, "_create_and_prepare_closed_issue_candidate", prepare_closed_issue)
    dispatch = MagicMock()
    monkeypatch.setattr(engine, "_process_single_candidate", dispatch)

    async def scenario():
        assert await engine.invalidate_entity("owner/repo", "issue", 1777, "first-delivery")
        worker = asyncio.create_task(engine._worker_loop("owner/repo", 0, "issue"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert await engine.invalidate_entity("owner/repo", "issue", 1777, "newer-delivery")
            await _drain_after_owned_callback(engine, worker, entered, release)
            await asyncio.wait_for(engine.queue.join(), timeout=1)
        finally:
            release.set()
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())
    assert prepared == [("owner/repo", 1777)]
    dispatch.assert_not_called()
    assert engine.active_workers[0] is None
    assert engine.invalidations.pending_count("owner/repo") == 1
    pending = engine.invalidations.claim("owner/repo")
    assert pending is not None
    assert pending.identity == EntityIdentity("owner/repo", "issue", 1777)
    assert pending.generation == 2


def test_producer_update_failure_during_drain_does_not_enter_error_backoff(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    engine = AutomationEngine(MagicMock(), AutomationConfig())
    entered = threading.Event()
    release = threading.Event()
    update_checks = []
    monkeypatch.setattr(engine, "_check_and_handle_closed_branch", lambda *_args: True)

    def fail_update_check():
        update_checks.append("started")
        entered.set()
        assert release.wait(10)
        raise RuntimeError("Update check interrupted while draining")

    monkeypatch.setattr("auto_coder.automation_engine.check_for_updates_and_restart", fail_update_check)

    async def scenario():
        producer = asyncio.create_task(engine._producer_loop("owner/repo"))
        await _drain_after_owned_callback(engine, producer, entered, release)

    asyncio.run(scenario())
    assert update_checks == ["started"]


def test_producer_startup_completion_during_drain_does_not_start_update_check(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    engine = AutomationEngine(MagicMock(), AutomationConfig())
    entered = threading.Event()
    release = threading.Event()

    def reconcile_closed_branch(_repo_name):
        entered.set()
        assert release.wait(10)
        return True

    monkeypatch.setattr(engine, "_check_and_handle_closed_branch", reconcile_closed_branch)
    update_check = MagicMock()
    monkeypatch.setattr("auto_coder.automation_engine.check_for_updates_and_restart", update_check)

    async def scenario():
        producer = asyncio.create_task(engine._producer_loop("owner/repo"))
        await _drain_after_owned_callback(engine, producer, entered, release)

    asyncio.run(scenario())
    update_check.assert_not_called()
