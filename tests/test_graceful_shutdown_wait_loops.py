"""Integration regressions for refill loops retaining a consumed cancellation."""

import asyncio
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from auto_coder.automation_config import AutomationConfig, CandidateProcessingResult
from auto_coder.automation_engine import AutomationEngine, EngineLifecycle
from auto_coder.implementation_slots import ImplementationSlotRepository
from auto_coder.util.gh_cache import OpenGitHubEntities, OpenGitHubIssue


def _capacity_refill_fixture(monkeypatch, tmp_path, outcome):
    """Control external work while retaining the real refill and drain paths."""
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(tmp_path / "routing.sqlite3"))
    github = MagicMock()
    github.get_open_entities_strict.return_value = OpenGitHubEntities(issues=[OpenGitHubIssue(10), OpenGitHubIssue(11)])
    github.get_issue_dispatch_snapshot_strict.side_effect = lambda _repo, number: {
        "number": number,
        "state": "open",
        "title": f"Issue {number}",
        "body": "## Requirements\nREQ-001: Implement the requested change.",
        "labels": [],
    }
    github.get_issue_details.side_effect = lambda snapshot: snapshot
    engine = AutomationEngine(github, AutomationConfig())
    engine.implementation_slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json")
    monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda _issue: True)

    # A scheduler notification supplies a real refill opportunity immediately.
    async def capacity_notification(_repo, _slots):
        engine._refill_wake_requested = True
        return 0

    monkeypatch.setattr(engine, "_run_due_reclamation_checks", capacity_notification)
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    candidates = []
    observations = []
    original_observe = engine._observe_refill_capacity

    async def observe_capacity(repo, slots, phase):
        observations.append((phase, engine.is_draining))
        return await original_observe(repo, slots, phase)

    monkeypatch.setattr(engine, "_observe_refill_capacity", observe_capacity)

    def process_candidate(_repo, candidate, **_kwargs):
        candidates.append(candidate.issue_number)
        if candidate.issue_number == 10:
            entered.set()
            assert release.wait(5), "The test did not release the admitted operation"
            completed.set()
            if outcome == "error":
                raise RuntimeError("Controlled late candidate failure")
        return CandidateProcessingResult(type="issue", number=candidate.issue_number, success=True)

    monkeypatch.setattr(engine, "_process_single_candidate", process_candidate)
    return engine, entered, release, completed, candidates, observations


def _run_capacity_drain_case(monkeypatch, tmp_path, outcome, *, process_signal=False):
    engine, entered, release, completed, candidates, observations = _capacity_refill_fixture(monkeypatch, tmp_path, outcome)

    async def scenario():
        engine._shutdown_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        engine._loop = loop
        if process_signal:
            loop.add_signal_handler(signal.SIGTERM, engine.request_graceful_shutdown, "SIGTERM")
        capacity = asyncio.create_task(engine._capacity_refill_loop("owner/repo"))
        drain = None
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            assert list(engine._critical_operations.values()) == ["capacity refill issue #10"]
            if process_signal:
                os.kill(os.getpid(), signal.SIGTERM)
                await engine._shutdown_event.wait()
            else:
                assert engine.request_graceful_shutdown("SIGTERM")
            drain = asyncio.create_task(engine._complete_graceful_drain([capacity]))
            while not capacity.cancelling():
                await asyncio.sleep(0)
            # Cancellation must retain ownership until the executor returns.
            await asyncio.sleep(0)
            assert not drain.done()
            assert not completed.is_set()
            release.set()
            if process_signal:
                # The parent process provides the watchdog. A surviving loop
                # cannot pass merely because asyncio.run cancels it on return.
                await drain
            else:
                await asyncio.wait_for(asyncio.shield(drain), timeout=2)
            assert completed.is_set()
            assert capacity.done()
            assert engine.lifecycle is EngineLifecycle.STOPPED
            assert not engine._critical_operations
            assert candidates == [10]
            assert not [phase for phase, draining in observations if draining]
        finally:
            release.set()
            if not capacity.done():
                capacity.cancel()
            if drain is not None and not drain.done():
                drain.cancel()
            await asyncio.gather(capacity, *([drain] if drain is not None else []), return_exceptions=True)
            if process_signal:
                loop.remove_signal_handler(signal.SIGTERM)

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["success", "error"])
def test_capacity_refill_stops_after_owned_work_settles_during_drain(monkeypatch, tmp_path, _use_real_sleep, outcome):
    """A consumed cancellation cannot enter another observation or sleep."""
    _run_capacity_drain_case(monkeypatch, tmp_path, outcome)


def test_capacity_refill_still_processes_following_candidates_while_running(monkeypatch, tmp_path, _use_real_sleep):
    engine, entered, release, completed, candidates, observations = _capacity_refill_fixture(monkeypatch, tmp_path, "success")
    release.set()
    assert asyncio.run(engine._refill_normal_implementation_slots("owner/repo")) is True
    assert entered.is_set() and completed.is_set()
    assert candidates == [10, 11]
    assert observations
    assert not any(draining for _phase, draining in observations)
    assert engine.lifecycle is EngineLifecycle.RUNNING
    assert not engine._critical_operations


def test_sigterm_refill_drain_exits_the_process(monkeypatch, tmp_path, _use_real_sleep):
    """Verify normal process exit with the production sleep interval unchanged."""
    repository = Path(__file__).resolve().parents[1]
    child_root = tmp_path / "child"
    child_root.mkdir()
    script = """
import sys
from pathlib import Path
import pytest
from tests.test_graceful_shutdown_wait_loops import _run_capacity_drain_case
with pytest.MonkeyPatch.context() as monkeypatch:
    _run_capacity_drain_case(monkeypatch, Path(sys.argv[1]), "success", process_signal=True)
print("NORMAL_PROCESS_EXIT", flush=True)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(repository), str(repository / "src")])
    with subprocess.Popen([sys.executable, "-c", script, str(child_root)], cwd=repository, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
            pytest.fail(f"SIGTERM left the capacity wait loop alive; watchdog killed the process.\n{stdout}\n{stderr}")
    assert process.returncode == 0, stderr
    assert "NORMAL_PROCESS_EXIT" in stdout
    assert "Automation engine graceful drain completed" in stderr
