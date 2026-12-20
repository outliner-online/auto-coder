"""SIGTERM during a real managed-family HTTP exchange, then a normal restart."""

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


@pytest.mark.parametrize("retained,stage", [(False, "family"), (True, "dependency"), (False, "installation"), (False, "resolver")])
def test_startup_family_drain(retained, stage, tmp_path, monkeypatch, _use_real_commands, _use_real_sleep):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    roots = (10, 20)
    issues = {}
    for n in roots:
        native = FamilyNative(PAIR, n)
        ManagedFamilyAuthority(native).submit(PRODUCT, n, f"submit-{n}", pair=PAIR, capture_submission=True)
        issues.update(native.issues)

    startup = WorkIdentity(PRODUCT, "startup", STARTUP_RECONCILIATION_STAGE)
    store = get_pending_work_store(PRODUCT)
    if retained:
        store.ensure_reevaluation(startup, (STARTUP_RECONCILIATION_EFFECT,))
    Path("issues.json").write_text(json.dumps(issues))
    boundary = "/dependencies/blocked_by" if retained else "/sub_issues"
    if stage == "installation":
        from tests.test_github_controller_auth import key

        config = tmp_path / ".auto-coder/org/changes"
        config.mkdir(parents=True, exist_ok=True)
        key(config / "test.pem")
        (config / "config.toml").write_text(f'[github-app-auto-coder-controller]\napp_id = 123\nprivate_key_path = "{config}/test.pem"\n')
        boundary = "/repos/org/changes/installation"
    Path("stage").write_text(stage)
    Path("hold").write_text(boundary)
    for interrupt in (True, False):
        reads = Path("reads")
        reads.write_text("")
        log = tmp_path / f"{interrupt}.log"
        env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "AUTO_CODER_DISABLE_AUTO_UPDATE": "1", "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        with log.open("w") as output, subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve().parent / "fixtures/startup_family_daemon.py")], env=env, cwd=tmp_path, stdout=output, stderr=subprocess.STDOUT) as child:
            try:
                deadline = time.monotonic() + 20
                while not (Path("held").exists() if interrupt else "Worker 0 started" in log.read_text()):
                    assert child.poll() is None and time.monotonic() < deadline, (reads, log.read_text()[-2500:])
                    time.sleep(0.02)
                assert "Startup GitHub reconciliation completed" in log.read_text()
                before = reads.read_text().splitlines()
                child.terminate()
                assert child.wait(timeout=4) == 0
                result = log.read_text()
                assert "Automation engine graceful drain completed" in result
                assert f"terminal stopped {not interrupt}" in result
                if interrupt:
                    assert Path("cancelled").exists()
                    assert before[-1].startswith("startup ") and before[-1].endswith(boundary)
                    if stage == "installation":
                        failures = [json.loads(line) for line in result.splitlines() if line.startswith('{"event":"wire_failure"')]
                        assert [(event["subsystem"], event["auth_kind"], event["app_id"], event["endpoint_template"]) for event in failures] == [("controller-auth", "app_jwt", 123, boundary)]
                        assert before[-2] == "startup /app"
                        assert "startup /repos/org/changes" not in before
                    else:
                        assert sum(path.endswith("/sub_issues") for path in before) == 1
                    assert reads.read_text().splitlines() == before
                    assert "No protected LLM invocation" in result
                    assert "Worker 0 started" not in result
                    assert sorted(p.root.issue for p in ManagedFamilyStore().active(PRODUCT)) == list(roots)
                    if retained:
                        pending = store.get(startup)
                        assert pending is not None and pending.unfinished_effects == (STARTUP_RECONCILIATION_EFFECT,)
                    Path("hold").unlink()
                else:
                    assert store.get(startup) is None
                    if stage == "installation":
                        assert "startup /app/installations/456/access_tokens" in before
                    for n in roots:
                        assert before.count(f"startup /repos/{PRODUCT}/issues/{n}/dependencies/blocked_by") == 2, before
            finally:
                if child.poll() is None:
                    child.kill()
