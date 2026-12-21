"""Production daemon with offline GitHub transport and startup timing probes."""

import json
import time
from pathlib import Path
from urllib.parse import unquote

import httpx
import uvloop

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine, logger
from auto_coder.cli_commands_main import _run_process_issues_daemon
from auto_coder.managed_family import ManagedFamilyStore
from auto_coder.util.gh_cache import GitHubClient

repo = "org/app"
engine = AutomationEngine(GitHubClient("fixture"), AutomationConfig(repo_name=repo))
issue = json.loads(Path("missed.json").read_text())


def record(event):
    with Path("events").open("a") as stream:
        print(time.monotonic(), event, file=stream)


def observe_log(message):
    text = message.record["message"]
    if text.startswith("Startup GitHub reconciliation completed"):
        record("sync")
    if text == "Worker 0 started":
        record("worker")


active = ManagedFamilyStore.active
begin_processing = engine.invalidations.begin_processing


def observe_active(store, repository):
    record("serving enumeration" if engine.startup_reconciled else "startup enumeration")
    return active(store, repository)


def observe_claim(claim):
    accepted = begin_processing(claim)
    if accepted:
        record(f"claim {claim.identity.entity_type} {claim.identity.number}")
    return accepted


def response(self, request):
    assert request.url.host == "api.github.com"
    path = unquote(request.url.path)
    record(("serving " if engine.startup_reconciled else "startup ") + path)
    if request.method != "GET":
        return httpx.Response(405)
    if path == f"/repos/{repo}/issues":
        return httpx.Response(200, json=[issue])
    if path == f"/repos/{repo}/pulls":
        return httpx.Response(200, json=[])
    if path == f"/repos/{repo}/issues/77":
        return httpx.Response(200, json=issue)
    for name, identity, branch in ((repo, 1, "main"), ("org/changes", 2, "plans")):
        if path == f"/repos/{name}":
            return httpx.Response(200, json={"id": identity, "full_name": name})
        if path == f"/repos/{name}/git/ref/heads/{branch}":
            return httpx.Response(200, json={"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": "a" * 40}})
    # An unrelated family cannot be read, including during normal maintenance.
    return httpx.Response(404, json={"message": "Not Found"})


async def async_response(self, request):
    result = response(self, request)
    return httpx.Response(result.status_code, headers=result.headers, stream=httpx.ByteStream(result.content))


logger.add(observe_log)
ManagedFamilyStore.active = observe_active
engine.invalidations.begin_processing = observe_claim
httpx.HTTPTransport.handle_request = response
httpx.AsyncHTTPTransport.handle_async_request = async_response
uvloop.run(_run_process_issues_daemon(engine, repo, False, "127.0.0.1", 0, "info", None, None))
print("terminal", engine.lifecycle.value, engine.startup_reconciled, flush=True)
