"""Production daemon with a file-controlled GitHub wire fixture."""

import asyncio
import json
import socket
import time
from pathlib import Path
from urllib.parse import unquote

import httpx
import uvloop

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli_commands_main import _run_process_issues_daemon
from auto_coder.util.gh_cache import GitHubClient, create_controller_client

stage = Path("stage").read_text()
issues = json.loads(Path("issues.json").read_text())


def response(request):
    assert request.url.host == "api.github.com"
    path = unquote(request.url.path)
    with Path("reads").open("a") as stream:
        print("serving" if engine.startup_reconciled else "startup", path, file=stream)
    if path == "/app":
        return httpx.Response(200, json={"id": 123, "slug": "controller"})
    if path == "/app/installations/456/access_tokens":
        assert request.method == "POST"
        body = json.loads(request.content)
        assert body["repositories"] == ["changes"]
        return httpx.Response(201, json={"token": "fixture-spec", "permissions": body["permissions"], "expires_at": "2099-01-01T00:00:00Z", "repository_selection": "selected", "repositories": [{"full_name": "org/changes"}]})
    if request.method != "GET":
        return httpx.Response(405)
    if Path("hold").exists() and path.endswith(Path("hold").read_text()):
        if stage != "resolver":
            Path("held").touch()
        return None
    if path == "/repos/org/changes/installation":
        return httpx.Response(200, json={"id": 456})
    for repo, identity, branch in (("org/app", 1, "main"), ("org/changes", 2, "plans")):
        if path == f"/repos/{repo}":
            return httpx.Response(200, json={"id": identity, "full_name": repo})
        if path == f"/repos/{repo}/git/ref/heads/{branch}":
            return httpx.Response(200, json={"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": "a" * 40}})
    if path.endswith(("/issues", "/pulls", "/sub_issues", "/blocked_by")):
        return httpx.Response(200, json=[])
    for number in issues:
        if path == f"/repos/org/app/issues/{number}":
            return httpx.Response(200, json=issues[number])
    return httpx.Response(404, json={"message": "Not Found"})


def sync_request(self, request):
    result = response(request)
    if result is None:
        time.sleep(30)
        raise httpx.ReadTimeout("held")
    return result


class AsyncPeer(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        result = response(request)
        if result is None:
            try:
                if stage == "resolver":
                    # Exercise HTTPX up to the controlled system resolver only.
                    assert isinstance(asyncio.get_running_loop(), asyncio.BaseEventLoop)
                    return await super().handle_async_request(request)
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                Path("cancelled").touch()
                raise
            raise httpx.ReadTimeout("held")
        return httpx.Response(result.status_code, headers=result.headers, stream=httpx.ByteStream(result.content))


def held_lookup(host, port, *args, **kwargs):
    assert stage == "resolver" and host in ("api.github.com", b"api.github.com") and port == 443
    Path("held").touch()
    time.sleep(30)
    raise socket.gaierror("held")


socket.getaddrinfo = held_lookup
httpx.HTTPTransport.handle_request = sync_request
httpx.AsyncHTTPTransport = AsyncPeer
repo = "org/app"
client = create_controller_client(repo, provided_token="fixture") if stage == "installation" else GitHubClient("fixture")
engine = AutomationEngine(client, AutomationConfig(repo_name=repo))
uvloop.run(_run_process_issues_daemon(engine, repo, False, "127.0.0.1", 0, "info", None, None))
print("terminal", engine.lifecycle.value, engine.startup_reconciled, flush=True)
