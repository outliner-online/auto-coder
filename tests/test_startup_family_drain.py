"""A missed Issue reaches a real daemon worker despite unreadable retained families."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from auto_coder.automation_engine import STARTUP_RECONCILIATION_EFFECT, STARTUP_RECONCILIATION_STAGE
from auto_coder.github_pending_work import WorkIdentity, get_pending_work_store
from auto_coder.managed_family import ManagedFamilyAuthority, ManagedFamilyStore
from tests.test_managed_family import FamilyNative
from tests.test_specification_work_state import PAIR, PRODUCT


@pytest.mark.parametrize("retained", [False, True])
def test_startup_without_family_sweep(retained, tmp_path, monkeypatch, _use_real_commands, _use_real_sleep):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    roots = (10, 20, 30)
    for n in roots:
        ManagedFamilyAuthority(FamilyNative(PAIR, n)).submit(PRODUCT, n, f"submit-{n}", pair=PAIR, capture_submission=True)

    startup = WorkIdentity(PRODUCT, "startup", STARTUP_RECONCILIATION_STAGE)
    store = get_pending_work_store(PRODUCT)
    if retained:
        store.ensure_reevaluation(startup, (STARTUP_RECONCILIATION_EFFECT,))
    # No webhook or local invalidation for this independent open Issue.
    Path("missed.json").write_text(json.dumps(FamilyNative(PAIR, 77).issues[77]))
    events = Path("events")
    events.touch()
    log = tmp_path / "daemon.log"
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "AUTO_CODER_DISABLE_AUTO_UPDATE": "1", "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    start = time.monotonic()
    with log.open("w") as output, subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve().parent / "fixtures/startup_family_daemon.py")], env=env, cwd=tmp_path, stdout=output, stderr=subprocess.STDOUT) as child:
        try:
            while "claim issue 77" not in events.read_text() or store.get(startup) is not None:
                assert child.poll() is None and time.monotonic() < start + 20, (events.read_text(), log.read_text()[-2500:])
                time.sleep(0.02)
            child.terminate()
            assert child.wait(timeout=5) == 0
        finally:
            if child.poll() is None:
                child.kill()
    assert "terminal stopped True" in log.read_text()
    records = [line.split(" ", 1) for line in events.read_text().splitlines()]
    names = [event for _, event in records]
    assert [event for event in names if event.startswith("startup ")] == [f"startup /repos/{PRODUCT}/pulls", f"startup /repos/{PRODUCT}/issues", f"startup /repos/{PRODUCT}/pulls"]
    milestones = ("sync", "worker", "claim issue 77")
    assert [event for event in names if event in milestones] == list(milestones)
    times = [float(records[names.index(event)][0]) for event in milestones]
    assert start <= times[0] <= times[1] <= times[2]
    print("process start, sync, worker, claim (seconds):", 0, *(stamp - start for stamp in times))
    assert sorted(p.root.issue for p in ManagedFamilyStore().active(PRODUCT)) == list(roots)
    assert store.get(startup) is None


def test_restart_recovers_only_interrupted_matching_adoption(tmp_path, monkeypatch, _use_real_commands):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.issue_stage_routing import IMPLEMENTATION_STAGE, implementation_classification
    from auto_coder.managed_family_admission import adopted_implementation_generation
    from tests.test_managed_family_admission import Scenario
    from tests.test_specification_candidate_publication import PRODUCT as repo

    scenario = Scenario(tmp_path, monkeypatch)
    scenario.adopt((11, 12))
    routing = AutomationEngine(scenario.github, AutomationConfig(repo_name=repo)).issue_stage_routing
    generation = adopted_implementation_generation(scenario.plan, 11, scenario.work.work(repo, 11).adopted)
    for number, value in ((11, generation), (12, "stale-generation"), (13, "unadopted")):
        arrival = routing.reconcile(implementation_classification(repo, number, value, 0, True, ()))
        assert routing.begin(arrival)

    scenario.github.reads.clear()
    engine = AutomationEngine(scenario.github, AutomationConfig(repo_name=repo))
    engine._recover_startup_stores(repo)
    recovered = engine.issue_stage_routing.pending(repo, IMPLEMENTATION_STAGE)
    assert [(row.target_number, row.generation) for row in recovered] == [(11, generation)]
    assert engine.issue_stage_routing.interrupted_implementations(repo) == (12, 13)
    assert engine.issue_stage_routing.begin(recovered[0])
    assert engine.issue_stage_routing.mark_implementation_owned(recovered[0])
    engine._recover_startup_stores(repo)
    assert engine.issue_stage_routing.pending(repo, IMPLEMENTATION_STAGE) == ()
    assert engine.issue_stage_routing.is_implementation_owned(repo, 11, generation)
    assert scenario.github.reads == []
