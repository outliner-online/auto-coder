"""Offline JSONL CLI: read stdin, optionally wait for an external release, exit."""

import json
import os
import signal
import sys
import time
from pathlib import Path

plan = json.loads(Path(os.environ["CLOUD_FIXTURE_PLAN"]).read_text())
sys.stdin.read()
for line in plan.get("stderr", []):
    sys.stderr.write(line)
sys.stderr.flush()
control = Path(".agent-tmp/cloud-control")
control.mkdir(parents=True, exist_ok=True)
(control / "arguments.json").write_text(json.dumps(sys.argv[1:]))
for line in plan["lines"]:
    sys.stdout.write(line)
    sys.stdout.flush()
(control / "alive").write_text(str(os.getpid()))
if plan.get("wait"):
    deadline = time.monotonic() + 20
    while not (control / "release").exists():
        if time.monotonic() > deadline:
            sys.exit(98)
        time.sleep(0.01)
if plan.get("signal"):
    os.kill(os.getpid(), signal.SIGTERM)
sys.exit(plan.get("exit", 0))
