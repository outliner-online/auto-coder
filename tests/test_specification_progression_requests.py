"""Count real registered specification progression requests against an isolated transport."""

import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Literal

import httpx
import pytest
from click.testing import CliRunner

from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli import main
from auto_coder.github_controller_auth import GitHubAppControllerAuth
from auto_coder.merge_operation_state import MergeOperationIdentity, get_merge_operation_store
from auto_coder.specification_candidates import SpecificationCandidateService
from auto_coder.specification_merge_runtime import specification_candidates_for_pair
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.util.gh_cache import GitHubClient, create_controller_client
from auto_coder.util.github_request_outcome import github_http_client, instrument_github_client
from tests.test_managed_specification_workflow import FamilyScenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_merge_attribution import APP


class ProgressionTransport:
    def __init__(self, env, *, change_head: bool, merge_policy: Literal["enabled", "unknown", "disabled"]):
        self.env = env
        self.change_head = change_head
        self.merge_policy = merge_policy
        self.policy_reads = []
        self.actor_verified = False
        self.changed_head_reads = 0
        self.pr_head = env.planning.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
        self.pr_message = git(env.s, "log", "-1", "--format=%B", self.pr_head)
        self.requests = Counter()
        self.mints = Counter()
        self.tokens = {}
        self.transport = httpx.MockTransport(self.send)

    def client(self, **kwargs):
        kwargs.setdefault("subsystem", "counted-specification")
        return github_http_client(transport=self.transport, **kwargs)

    def auth_client(self, client, **kwargs):
        assert client is None
        return instrument_github_client(httpx.Client(transport=self.transport), **kwargs)

    def send(self, request):
        assert request.url.host == "api.github.com"
        method, path = request.method, request.url.path
        token = request.headers["authorization"].split()[-1]
        repo = f"/repos/{SPEC}"
        pull = repo + "/pulls/61"
        self.requests[method, path] += 1
        status = 200
        if path == "/app":
            assert method == "GET" and token == "fixture-jwt"
            body = {"id": 91, "slug": "test-specification-controller"}
        elif path == repo + "/installation":
            assert method == "GET" and token == "fixture-jwt"
            body = {"id": 93}
        elif path == "/app/installations/93/access_tokens":
            assert method == "POST" and token == "fixture-jwt"
            data = json.loads(request.content)
            assert data["repositories"] == [SPEC.split("/")[1]]
            permissions = tuple(sorted(data["permissions"].items()))
            self.mints[permissions] += 1
            issued = f"fixture-token-{len(self.tokens)}"
            self.tokens[issued] = data["permissions"]
            status = 201
            body = {"token": issued, "expires_at": "2099-01-01T00:00:00Z", "permissions": data["permissions"], "repository_selection": "selected", "repositories": [{"full_name": SPEC}]}
        elif path == "/users/test-specification-controller[bot]":
            assert method == "GET" and self.tokens[token] == {"contents": "write"}
            assert self.policy_reads == [token]
            self.actor_verified = True
            body = APP
        elif path == pull + "/merge":
            assert method == "PUT" and self.tokens[token] == {"contents": "write"}
            assert self.policy_reads == [token] and self.actor_verified
            return self.env.merge(request)
        elif path == pull:
            assert method == "GET" and self.tokens[token] == {"pull_requests": "read"}
            body = {**self.env.planning.get_pull_request_metadata_strict(SPEC, 61), "commits": 1, "labels": []}
            if self.change_head and self.actor_verified:
                body["head"] = {**body["head"], "sha": self.env.spec_base}
                self.changed_head_reads += 1
        elif path == pull + "/commits":
            assert method == "GET" and self.tokens[token] == {"pull_requests": "read"}
            body = [{"sha": self.pr_head, "commit": {"message": self.pr_message}}]
        elif path == pull + "/reviews":
            assert method == "GET" and self.tokens[token] == {"pull_requests": "read"}
            body = self.env.planning.get_pr_reviews_strict(SPEC, 61, require_complete=True)
        elif path == repo + "/issues/61/comments":
            assert method == "GET" and self.tokens[token] == {"issues": "read"}
            body = []
        elif path.startswith(repo + "/commits/") and path.endswith("/check-runs"):
            assert method == "GET" and self.tokens[token] == {"checks": "read"}
            head = path.split("/")[-2]
            body = {"check_runs": self.env.planning.get_check_runs_for_ref_strict(SPEC, head)}
        elif path == repo:
            permissions = self.tokens[token]
            assert method == "GET" and permissions in ({"metadata": "read"}, {"contents": "read"}, {"contents": "write"})
            assert request.headers["cache-control"] == "no-cache"
            body = {"full_name": SPEC, "id": PAIR.specification.repository_id}
            if permissions == {"contents": "write"}:
                self.policy_reads.append(token)
                if self.merge_policy != "unknown":
                    body.update(allow_squash_merge=self.merge_policy == "enabled", allow_merge_commit=False, allow_rebase_merge=False)
        elif path == repo + "/git/ref/heads/planned":
            assert method == "GET" and self.tokens[token] == {"contents": "read"}
            body = self.env.planning.get_ref(*SPEC.split("/"), "heads/planned")
        elif path == repo + "/branches/planned":
            assert method == "GET" and self.tokens[token] == {"contents": "read"}
            assert request.headers["cache-control"] == "no-cache"
            body = {"name": "planned", "protected": False}
        elif path == "/graphql":
            assert method == "POST"
            data = json.loads(request.content)
            assert data["variables"] == dict(zip(("owner", "name"), SPEC.split("/")), number=61, cursor=None)
            if "reviewThreads(" in data["query"]:
                assert self.tokens[token] == {"metadata": "read"}
                pr = {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}}
            else:
                assert "closingIssuesReferences(" in data["query"]
                assert self.tokens[token] == {"issues": "read", "pull_requests": "read"}
                pr = {
                    "number": 61,
                    "repository": {"nameWithOwner": SPEC},
                    "headRefOid": self.env.planning.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"],
                    "updatedAt": "2026-12-30T00:00:00Z",
                    "autoMergeRequest": None,
                    "mergeQueueEntry": None,
                    "closingIssuesReferences": {"totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False}},
                }
            body = {"data": {"repository": {"nameWithOwner": SPEC, "pullRequest": pr}}}
        else:
            pytest.fail(f"Unexpected GitHub endpoint {method} {path}")
        return httpx.Response(status, json=body, request=request)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize(
    ("change_head", "merge_policy", "operator"),
    [(False, "enabled", False), (True, "enabled", False), (False, "unknown", False), (False, "disabled", False), (False, "enabled", True), (True, "enabled", True)],
    ids=["adopt", "changed-head", "unknown-policy", "disabled-policy", "operator-adopt", "operator-changed-head"],
)
async def test_ready_specification_reaches_merge_with_counted_repository_controller_requests(tmp_path, monkeypatch, change_head, merge_policy, operator):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    native_reviews = env.planning.get_pr_reviews_strict

    def reviews(*args, **kwargs):
        return [{**entry, "submitted_at": None} for entry in native_reviews(*args, **kwargs)]

    monkeypatch.setattr(env.planning, "get_pr_reviews_strict", reviews)
    assert env.submit()["groups"][0]["specification_pr"] == 61
    await env.engine._reconcile_registered_planning_prs(PRODUCT)
    (ready,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
    result = await env.candidates(env.github, PAIR).assess(env.engine, ready)
    assert result.status == "ready", result.detail
    wire = ProgressionTransport(env, change_head=change_head, merge_policy=merge_policy)

    # The fixture supplies the original product Issue and the independent reviewer.
    # Registered observation, candidate assembly, authorization and merge use the real S client.
    product = GitHubClient(repository=PRODUCT)
    for name in ("get_issue_dispatch_snapshot_strict", "get_direct_sub_issues_strict", "get_parent_issue_details_strict", "get_blocked_by_strict", "get_repository", "get_repository_branch", "api_for"):
        monkeypatch.setattr(product, name, getattr(env.github, name))
    engine = AutomationEngine(product, env.config)
    monkeypatch.chdir(env.p)
    monkeypatch.setattr("auto_coder.specification_merge_runtime.specification_candidates_for_pair", specification_candidates_for_pair)
    monkeypatch.setattr("auto_coder.specification_merge_runtime._object_checkout", lambda identity: env.s)

    def unexpected_review(_):
        pytest.fail("Ready candidate should not invoke a reviewer again")

    def candidates(*args, **kwargs):
        service = SpecificationCandidateService(*args, **kwargs, prompt_runner=unexpected_review)
        service.publisher.reviewer_for = lambda _: env.planning.reviewer
        return service

    monkeypatch.setattr("auto_coder.specification_merge_runtime.SpecificationCandidateService", candidates)
    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", create_controller_client)
    monkeypatch.setattr("auto_coder.util.gh_cache.github_http_client", wire.client)
    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", wire.client)
    monkeypatch.setattr("auto_coder.github_controller_auth.instrument_github_client", wire.auth_client)
    monkeypatch.setattr(GitHubAppControllerAuth, "_jwt", lambda _: "fixture-jwt")
    config = Path.home() / ".auto-coder" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    key = tmp_path / "synthetic.pem"
    key.touch()
    config.write_text(f'[github-app-auto-coder-controller]\napp_id = 91\nprivate_key_path = "{key}"\n')

    async def no_new_submissions(_):
        pass

    async def finish_iteration(_):
        engine.request_graceful_shutdown("fixture progression completed")

    monkeypatch.setattr(engine, "_discover_changed_submissions", no_new_submissions)
    monkeypatch.setattr(engine, "_advance_managed_specifications", finish_iteration)
    if operator:

        def client(repository, **kwargs):
            return product if repository == PRODUCT else create_controller_client(repository, **kwargs)

        monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", client)
        generation = WorkStateStore().work(PRODUCT, 7).generation
        args = ["management", "advance-specification", "--repo", PRODUCT, "--spec-repo", SPEC, "--pr", "61", "--expected-head", ready.head_sha, "--expected-generation", f"7={generation}"]
        outcome = await asyncio.to_thread(CliRunner().invoke, main, args)
        assert outcome.exit_code == (3 if change_head else 0), (outcome.output, outcome.exception)
        report = json.loads(outcome.output)
        assert report["status"] == ("pending" if change_head else "adopted")
        assert report["adopted_commit"] == ("" if change_head else git(env.s, "rev-parse", "planned"))
    else:
        await engine._specification_progression_loop(PRODUCT)

    adopted = WorkStateStore().work(PRODUCT, 7).adopted
    repo = f"/repos/{SPEC}"
    pull = repo + "/pulls/61"
    assert len(wire.policy_reads) == 1
    assert wire.mints[(("contents", "write"),)] == 1
    if merge_policy != "enabled":
        assert not wire.actor_verified
        assert wire.requests["PUT", pull + "/merge"] == 0
        assert env.sends == [] and adopted is None
        assert get_merge_operation_store().get(MergeOperationIdentity("https://api.github.com", SPEC, 61)) is None
        return

    assert wire.actor_verified
    if change_head:
        assert wire.changed_head_reads > 0
        assert wire.requests["PUT", pull + "/merge"] == 0
        assert env.sends == [] and adopted is None
        return

    assert adopted is not None and adopted.commit == git(env.s, "rev-parse", "planned")
    assert adopted.path == "changes/7.md" and adopted.pr_number == 61
    assert env.sends == [ready.head_sha]
    assert wire.requests == Counter(
        {
            ("GET", "/app"): 10,
            ("GET", repo + "/installation"): 10,
            ("POST", "/app/installations/93/access_tokens"): 10,
            ("GET", pull): 30,
            ("GET", pull + "/reviews"): 5,
            ("GET", pull + "/commits"): 1,
            ("GET", repo + "/issues/61/comments"): 5,
            ("GET", repo + f"/commits/{ready.head_sha}/check-runs"): 6,
            ("GET", repo): 7,
            ("GET", repo + "/git/ref/heads/planned"): 6,
            ("GET", repo + "/branches/planned"): 5,
            ("POST", "/graphql"): 6,
            ("GET", "/users/test-specification-controller[bot]"): 1,
            ("PUT", pull + "/merge"): 1,
        }
    )
    assert wire.mints == Counter(
        {
            (("pull_requests", "read"),): 2,
            (("checks", "read"),): 2,
            (("issues", "read"),): 1,
            (("metadata", "read"),): 1,
            (("contents", "read"),): 2,
            (("contents", "write"),): 1,
            (("issues", "read"), ("pull_requests", "read")): 1,
        }
    )
