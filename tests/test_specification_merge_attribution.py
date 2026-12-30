"""Replay the #3403 credential-class failure at the registered specification scheduler."""

import json
from copy import copy
from pathlib import Path

import httpx
import pytest
from loguru import logger

from auto_coder.automation_engine import AutomationEngine
from auto_coder.github_controller_auth import ControllerAppConfig, GitHubAppControllerAuth
from auto_coder.managed_family_admission import managed_family_gate
from auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationIdentity, get_merge_operation_store
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_request_outcome import github_http_client
from tests.test_managed_specification_workflow import FamilyScenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_use_real_commands")]
APP = {"id": 92, "login": "test-specification-controller[bot]", "type": "Bot"}
HUMAN = {"id": 97, "login": "fixture-maintainer", "type": "User"}
# Preserved from the saved #52 incident; the fixture substitutes its own repo,
# PR and Git objects for the original request target and OIDs.
INCIDENT_REQUEST_ID = "F6FA:32B722:6DE46D:B2C482:6B29713B"


class Replay:
    def __init__(self, path, monkeypatch, fault):
        self.env = FamilyScenario(path, monkeypatch, (), {})
        self.fault = fault
        self.native = self.env.planning.get_pull_request_metadata_strict
        self.fixture = httpx.MockTransport(self.route)
        self.app_paths = []
        self.permission_reads = []
        self.policy_reads = []
        self.merge_requests = []
        self.hidden_actor = False
        self.dropped = False
        self.identity = MergeOperationIdentity("https://api.github.com", SPEC, 61)

    def connect(self, patch):
        # Only the JWT wire value is synthetic. The production provider verifies the
        # App, destination installation, token grant and bot account from HTTP.
        wire = self.client(subsystem="controller-auth")
        provider = GitHubAppControllerAuth(SPEC, ControllerAppConfig(91, Path("unused-test-key")), wire, "https://api.github.com", lambda: 1_800_000_000)
        patch.setattr(provider, "_jwt", lambda: "fixture-jwt")
        real = GitHubClient(token="available-personal-token") if self.fault == "personal" else GitHubClient(auth_provider=provider, repository=SPEC)
        planning = self.env.planning
        patch.setattr(planning, "_credential_for", real._credential_for)
        patch.setattr(planning, "get_authenticated_controller_identity", real.get_authenticated_controller_identity)
        # Keep the ordinary fixture's Git object and review setup. This PR's live
        # identity and mutation both go through the canonical production HTTP ingress.
        patch.setattr(planning, "get_pull_request_metadata_strict", real.get_pull_request_metadata_strict)
        patch.setattr("auto_coder.util.gh_cache.github_http_client", self.client)
        patch.setattr("auto_coder.util.gh_cache.get_caching_client", self.client)
        planning.api.repos.get_collaborator_permission_level = real.api_for(SPEC, required_permissions={"metadata": "read"}).repos.get_collaborator_permission_level
        fixture_api_for = planning.api_for

        def api_for(repository, **options):
            api = fixture_api_for(repository, **options)
            if options.get("required_permissions") not in ({"metadata": "read"}, {"contents": "write"}):
                return api
            api = copy(api)
            api.repos = copy(api.repos)
            api.repos.get = real.api_for(repository, **options).repos.get
            return api

        patch.setattr(planning, "api_for", api_for)

    def client(self, **kwargs):
        kwargs.setdefault("subsystem", "fixture-rest")
        return github_http_client(transport=self.fixture, **kwargs)

    def route(self, request):
        assert request.url.host == "api.github.com"
        method, path = request.method, request.url.path
        token = request.headers["authorization"].split()[-1]
        pulls = f"/repos/{SPEC}/pulls/61"
        if path == "/app":
            assert method == "GET" and token == "fixture-jwt"
            body = {"id": 91, "slug": "test-specification-controller"}
        elif path == f"/repos/{SPEC}/installation":
            assert method == "GET" and token == "fixture-jwt"
            self.app_paths.append(path)
            body = {"id": 93}
        elif path == "/app/installations/93/access_tokens":
            assert method == "POST" and token == "fixture-jwt"
            grant = json.loads(request.content)
            assert grant["repositories"] == [SPEC.split("/")[1]]
            write = grant["permissions"] == {"contents": "write"}
            metadata = grant["permissions"] == {"metadata": "read"}
            body = {
                "token": "spec-write" if write else "spec-metadata" if metadata else "spec-read",
                "expires_at": "2030-01-01T00:00:00Z",
                "permissions": {"contents": "read"} if write and self.fault == "grant" else grant["permissions"],
                "repository_selection": "selected",
                "repositories": [{"full_name": PRODUCT if write and self.fault == "repository" else SPEC}],
            }
        elif path == "/users/test-specification-controller[bot]":
            assert method == "GET" and token == "spec-write"
            body = {**APP, "id": 91} if self.fault == "identity" else APP
        elif path == f"/repos/{SPEC}":
            assert method == "GET" and request.headers["Cache-Control"] == "no-cache"
            self.policy_reads.append(token)
            body = {"full_name": SPEC, "id": PAIR.specification.repository_id, "archived": False}
            # The Beta metadata response contained identity, but no merge flags.
            if token in {"spec-write", "available-personal-token"}:
                if self.fault == "policy-forbidden":
                    return httpx.Response(403, json={"message": "Resource not accessible by integration"}, request=request)
                if self.fault == "policy-disabled":
                    body.update(allow_squash_merge=False, allow_merge_commit=False, allow_rebase_merge=False, allow_auto_merge=True)
                elif self.fault == "policy-unknown":
                    body.update(allow_squash_merge=False, allow_merge_commit="true")
                elif self.fault != "policy-omitted":
                    body.update(allow_squash_merge=True, allow_merge_commit=True, allow_rebase_merge=True, allow_auto_merge=False)
                if self.fault == "policy-wrong-id":
                    body["id"] = PAIR.implementation.repository_id
                elif self.fault == "policy-wrong-name":
                    body["full_name"] = PRODUCT
            else:
                assert token == "spec-metadata"
        elif path == pulls:
            assert method == "GET" and token == ("available-personal-token" if self.fault == "personal" else "spec-read")
            body = self.native(SPEC, 61)
            if self.hidden_actor:
                body.pop("merged_by", None)
        elif path == pulls + "/merge":
            self.merge_requests.append((method, token))
            assert method == "PUT"
            if token == "available-personal-token" and self.fault == "personal":
                response = self.env.merge(request, read=self.native)
                self.env.planning.pulls[61]["merged_by"] = HUMAN
                response.headers["X-GitHub-Request-Id"] = INCIDENT_REQUEST_ID
                return response
            assert token == "spec-write"
            response = self.env.merge(request, read=self.native)
            if self.dropped:
                raise httpx.ReadTimeout("Fixture response lost after the PUT", request=request)
            return response
        elif path == f"/repos/{SPEC}/collaborators/{HUMAN['login']}/permission":
            assert method == "GET" and token == "spec-metadata"
            self.permission_reads.append(path)
            body = {"permission": "read" if self.fault == "authorization" else "write", "user": {**HUMAN, "id": 666} if self.fault == "actor-mismatch" else HUMAN}
        else:
            pytest.fail(f"Unexpected GitHub target {method} {path}")
        return httpx.Response(200, json=body, request=request)

    async def reviewed(self):
        assert self.env.submit()["groups"][0]["specification_pr"] == 61
        seen = await self.observe(self.env.engine)
        outcome = await self.env.candidates(self.env.github, PAIR).assess(self.env.engine, seen)
        assert outcome.status == "ready", outcome.detail
        return seen

    async def observe(self, engine):
        await engine._reconcile_registered_planning_prs(PRODUCT)
        (seen,) = engine.current_planning_pr_observations(PRODUCT, "specification")
        return seen

    async def restart(self):
        engine = AutomationEngine(self.env.github, self.env.config)
        await self.observe(engine)
        await engine._advance_registered_specification_merges(PRODUCT)

    def manual_merge(self, head):
        # Integrate via the fixture server without issuing a controller request.
        url = f"https://api.github.com/repos/{SPEC}/pulls/61/merge"
        response = self.env.merge(httpx.Request("PUT", url, json={"sha": head, "merge_method": "squash"}), read=self.native)
        self.env.sends.pop()
        self.env.planning.pulls[61]["merged_by"] = HUMAN
        return response.json()["sha"]

    def effect(self):
        operation = get_merge_operation_store().get(self.identity)
        return operation.effect(EffectName.MERGE) if operation else None


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("", ""),
        ("policy-disabled", "No supported synchronous merge method is enabled in the specification repository"),
        ("policy-unknown", "Synchronous merge policy is unavailable for the specification repository"),
        ("policy-omitted", "Synchronous merge policy is unavailable for the specification repository"),
        ("policy-wrong-id", "Native specification repository differs from the recorded target"),
        ("policy-wrong-name", "Native specification repository differs from the recorded target"),
        ("policy-forbidden", "GitHub request failed: forbidden_unclassified"),
    ],
    ids=["enabled", "explicitly-disabled", "incomplete", "omitted", "wrong-id", "wrong-name", "forbidden"],
)
async def test_scheduler_reads_live_repository_merge_policy_with_existing_contents_grant(tmp_path, monkeypatch, fault, reason):
    replay = Replay(tmp_path, monkeypatch, fault)
    seen = await replay.reviewed()
    replay.connect(monkeypatch)
    messages = []
    sink = logger.add(messages.append, format="{message}", filter="auto_coder.automation_engine")
    try:
        await replay.env.engine._advance_registered_specification_merges(PRODUCT)
    finally:
        logger.remove(sink)

    work = WorkStateStore()
    if reason:
        assert any(f"Specification merge for {SPEC}#61 remains pending:" in line and reason in line for line in messages), messages
        assert work.work(PRODUCT, 7).adopted is None
        assert replay.effect() is None
        assert replay.merge_requests == [] and replay.env.sends == []
    else:
        operation = work.specification(seen.binding_id)
        assert operation.reason == "Verified Controller App merge", messages
        assert replay.merge_requests == [("PUT", "spec-write")]
        assert replay.env.sends == [seen.head_sha]
        effect = replay.effect()
        assert effect.state is EffectState.CONFIRMED_COMPLETE
        assert effect.receipt.target_head_sha == seen.head_sha
        assert effect.receipt.merge_commit_sha == operation.result_sha
    assert replay.policy_reads == ["spec-write"]


@pytest.mark.parametrize("fault", ["", "repository", "grant", "personal", "identity"])
async def test_scheduler_checks_destination_app_grant_before_mutation_and_confirms_native_actor(tmp_path, monkeypatch, fault):
    replay = Replay(tmp_path, monkeypatch, fault)
    seen = await replay.reviewed()
    replay.connect(monkeypatch)
    replay.hidden_actor = not fault
    await replay.env.engine._advance_registered_specification_merges(PRODUCT)
    if fault:
        assert replay.merge_requests == [] and replay.env.sends == []
        assert replay.policy_reads == {"grant": [], "repository": [], "identity": ["spec-write"], "personal": ["available-personal-token"]}[fault]
        assert replay.effect() is None
        assert replay.permission_reads == []
        assert WorkStateStore().work(PRODUCT, 7).adopted is None
        return
    assert WorkStateStore().work(PRODUCT, 7).adopted is None
    effect = replay.effect()
    assert effect.state is EffectState.DELIVERY_UNKNOWN
    assert (effect.sender_binding.repository, effect.sender_binding.installation_id, effect.sender_binding.bot_account_id) == (SPEC, 93, APP["id"])
    assert replay.app_paths and set(replay.app_paths) == {f"/repos/{SPEC}/installation"}
    replay.hidden_actor = False
    await replay.restart()
    operation = WorkStateStore().specification(seen.binding_id)
    assert operation.reason == "Verified Controller App merge"
    assert replay.effect().state is EffectState.CONFIRMED_COMPLETE
    assert operation.result_sha == replay.env.planning.pulls[61]["merge_commit_sha"] == replay.effect().receipt.merge_commit_sha
    assert replay.env.sends == [seen.head_sha] and replay.merge_requests == [("PUT", "spec-write")]


@pytest.mark.parametrize("prior", ["absent", "timeout"])
@pytest.mark.parametrize("fault", ["", "authorization", "actor-mismatch", "missing-actor", "expected-app-actor", "different-bot", "head", "missing-head", "content", "ci", "missing-ci", "review", "role"])
async def test_scheduler_adopts_only_independently_verified_manual_integration(tmp_path, monkeypatch, prior, fault):
    replay = Replay(tmp_path, monkeypatch, fault)
    seen = await replay.reviewed()
    replay.connect(monkeypatch)
    native = replay.env.planning.pulls[61]
    if fault == "content":
        replay.env.merge_tree = replay.env.spec_base + "^{tree}"
    if prior == "timeout":
        replay.dropped = True
        replay.hidden_actor = True
        await replay.env.engine._advance_registered_specification_merges(PRODUCT)
        assert replay.effect().state is EffectState.DELIVERY_UNKNOWN and replay.effect().receipt is None
        assert WorkStateStore().work(PRODUCT, 7).adopted is None
        native["merged_by"] = HUMAN
        result = native["merge_commit_sha"]
        replay.hidden_actor = False
    else:
        result = replay.manual_merge(seen.head_sha)
    if fault in {"head", "missing-head", "role"}:
        await replay.observe(replay.env.engine)
    if fault == "head":
        original = replay.native
        replay.native = lambda *args: {**(pr := original(*args)), "head": {**pr["head"], "sha": replay.env.spec_base}}
    elif fault == "missing-head":
        native["head"].pop("sha", None)
        original = replay.native
        replay.native = lambda *args: {**(pr := original(*args)), "head": {**pr["head"], "sha": None}}
    elif fault == "missing-actor":
        native.pop("merged_by")
    elif fault == "expected-app-actor":
        native["merged_by"] = APP
    elif fault == "different-bot":
        native["merged_by"] = {**APP, "id": 98}
    elif fault in {"ci", "missing-ci"}:
        replay.env.planning.required_check = "failure"
        if fault == "missing-ci":
            monkeypatch.setattr(replay.env.planning, "get_check_runs_for_ref_strict", lambda *args: [])
    elif fault == "role":
        from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository

        operation = WorkStateStore().specification(seen.binding_id)
        retired = WorkflowPrBindingRepository(SPEC).retire(seen.binding_id, prepared_binding=operation.binding)
        assert retired.disposition is WorkflowBindingDisposition.CONFIRMED
    elif fault == "review":
        monkeypatch.setattr(replay.env.planning, "get_pr_reviews_strict", lambda *args, **kwargs: [{"state": "CHANGES_REQUESTED", "user": {"login": "reviewer"}, "commit_id": seen.head_sha}])
    if fault in {"head", "missing-head", "role"}:
        await replay.env.engine._advance_registered_specification_merges(PRODUCT)
    else:
        await replay.restart()
    assert replay.env.sends == ([seen.head_sha] if prior == "timeout" else [])
    assert replay.effect() is None if prior == "absent" else replay.effect().state is EffectState.DELIVERY_UNKNOWN and replay.effect().receipt is None
    store = WorkStateStore()
    adopted = store.work(PRODUCT, 7).adopted
    operation = store.specification(seen.binding_id)
    if fault:
        expected = {
            "authorization": "write authority",
            "actor-mismatch": "write authority",
            "missing-actor": "actor evidence is unavailable",
            "expected-app-actor": "correlated Controller" if prior == "timeout" else "actor differs",
            "different-bot": "actor differs",
            "head": "reviewed head",
            "missing-head": "reviewed head",
            "content": "changes/7.md",
            "ci": "CI evidence",
            "missing-ci": "CI or review verification failed",
            "review": "requested changes",
            "role": "registered role",
        }
        assert adopted is None and operation.state != "adopted"
        assert expected[fault] in operation.reason
    else:
        assert operation.reason == "Externally verified manual adoption"
        assert (adopted.commit, adopted.head_sha, adopted.path) == (result, seen.head_sha, "changes/7.md")
        assert store.work(PRODUCT, 7).hold is None
        assert managed_family_gate(replay.env.github, PRODUCT, 7).eligible


async def test_independent_manual_adoption_does_not_promote_an_unverified_controller_response(tmp_path, monkeypatch):
    replay = Replay(tmp_path, monkeypatch, "")
    seen = await replay.reviewed()
    replay.connect(monkeypatch)
    replay.hidden_actor = True
    await replay.env.engine._advance_registered_specification_merges(PRODUCT)
    evidence = replay.effect()
    assert evidence.state is EffectState.DELIVERY_UNKNOWN and evidence.receipt is not None
    pr = replay.env.planning.pulls[61]
    pr["merged_by"] = HUMAN
    replay.hidden_actor = False
    await replay.restart()
    work = WorkStateStore()
    assert work.specification(seen.binding_id).reason == "Externally verified manual adoption"
    assert work.work(PRODUCT, 7).adopted.commit == pr["merge_commit_sha"]
    assert managed_family_gate(replay.env.github, PRODUCT, 7).eligible
    assert replay.effect() == evidence
    assert replay.merge_requests == [("PUT", "spec-write")]
