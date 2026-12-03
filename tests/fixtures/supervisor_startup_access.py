"""Controlled CLI ingress: local HTTP access check and inert dispatch event only."""

import contextlib
import json
import os
from pathlib import Path

import httpx

from auto_coder import cli
from auto_coder.util import github_request_outcome

root = Path(os.environ["AUTO_CODER_RUNTIME_ROOT"])


def event(name):
    with (root / "events.jsonl").open("a") as handle:
        handle.write(json.dumps({"event": name, "pid": os.getpid(), "runtime": json.loads(os.environ["AUTO_CODER_STARTUP_BINDING"])["runtime_id"] if "AUTO_CODER_STARTUP_BINDING" in os.environ else None}) + "\n")


class LocalClient:
    def get(self, _url, **kwargs):
        event("access")
        return httpx.get((root / "access-url").read_text(), **kwargs)


@contextlib.contextmanager
def local_client(**_kwargs):
    yield LocalClient()


def inert_dispatch(**_kwargs):
    event("dispatch")
    # The CLI must have revoked the startup-failure capability before dispatch.
    assert "AUTO_CODER_STARTUP_BINDING" not in os.environ


github_request_outcome.github_http_client = local_client
cli.process_issues.callback = inert_dispatch
os.environ["GITHUB_TOKEN"] = "controlled-fixture-token"
os.environ["AUTO_CODER_DISABLE_AUTO_UPDATE"] = "1"
event("child")
try:
    cli.main(args=["process-issues", "--repo", os.environ["AUTO_CODER_REPOSITORY"]])
finally:
    event("exit")
