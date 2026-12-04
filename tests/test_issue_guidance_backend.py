"""Configuration-to-worker regressions with provider and GitHub test doubles."""

import asyncio
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from auto_coder import cli_helpers
from auto_coder.issue_guidance_correction import PATH, digest
from auto_coder.llm_backend_config import LLMBackendConfiguration, active_repo_context, get_llm_config
from auto_coder.release_maintenance import GuidanceAuthorization
from auto_coder.release_maintenance_worker import ReleaseMaintenanceBridge
from auto_coder.worker_management_bridge import BridgeIdentity, WorkerManagementBridge
from tests.test_issue_guidance_correction import BODY, NEW_GUIDANCE

pytestmark = pytest.mark.usefixtures("_use_real_sleep")


@pytest_asyncio.fixture
async def heartbeat():
    # A local ASGI exercise must keep ticking while worker threads settle,
    # including sandboxes where socket-based loop wakeups are unavailable.
    async def tick():
        while True:
            await asyncio.sleep(0.01)

    task = asyncio.create_task(tick())
    yield
    await asyncio.get_running_loop().shutdown_default_executor()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path / "base.toml"
    base.write_text('[backend]\norder = ["muse"]\n[backend_for_noedit]\norder = ["muse"]\n[backend_issue_adversarial_validation]\norder = ["muse"]\n[backends.muse]\nbackend_type = "muse"\n[backends.codex]\nbackend_type = "codex"\n')
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(base))
    override = tmp_path / ".auto-coder" / "outliner-online" / "auto-coder" / "llm_config.toml"
    override.parent.mkdir(parents=True)
    override.write_text('[backend_issue_guidance_correction]\nbackend = "codex"\n')
    return base, override


@pytest.mark.parametrize("maintenance", [False, True])
@pytest.mark.parametrize("selection", ["codex", "alias", "absent", "empty", "unknown", "unsupported", "disabled", "conflicting_type", "unavailable", "quota_unavailable", "bad_output", "multiple_providers", "closed", "stale_body", "changed_revision"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("heartbeat")
async def test_configured_worker_generation_keeps_guarded_publication(configured, tmp_path, monkeypatch, maintenance, selection):
    from auto_coder import codex_client, worker_management_bridge

    base, override = configured
    if selection == "absent":
        override.write_text("")
    elif selection == "empty":
        override.write_text("[backend_issue_guidance_correction]\n")
    elif selection == "unknown":
        override.write_text('[backend_issue_guidance_correction]\nbackend = "unknown"\n')
    elif selection == "alias":
        override.write_text('[backend_issue_guidance_correction]\nbackend = "guidance-codex"\n[backends.guidance-codex]\nbackend_type = "codex"\n')
    elif selection in {"unsupported", "disabled", "conflicting_type"}:
        with base.open("a") as handle:
            handle.write("enabled = false\n" if selection == "disabled" else "")
        if selection != "disabled":
            base.write_text(base.read_text().replace('[backends.codex]\nbackend_type = "codex"', '[backends.codex]\nbackend_type = "codex-cloud"' if selection == "unsupported" else '[backends.codex]\nbackend_type = "muse"'))

    constructions = []
    calls = []
    legacy = []
    writes = []
    body = BODY
    updated = "v1"

    class Provider:
        def __init__(self, **kwargs):
            constructions.append(kwargs)
            self.use_noedit_options = kwargs["use_noedit_options"]
            self.config_backend = get_llm_config().get_backend_config(kwargs["backend_name"])

        def _run_llm_cli(self, prompt, is_noedit=False):
            calls.append((prompt, is_noedit))
            assert get_llm_config().backend_issue_guidance_correction == ("guidance-codex" if selection == "alias" else "codex")
            if selection == "unavailable":
                raise RuntimeError("provider unavailable")
            if selection == "quota_unavailable":
                from auto_coder.exceptions import AutoCoderUsageLimitError

                raise AutoCoderUsageLimitError("provider unavailable")
            return json.dumps({"guidance": "## Requirements\nchanged" if selection == "bad_output" else NEW_GUIDANCE})

        def get_last_session_id(self):
            return None

    def old_route(kind):
        legacy.append(kind)
        # The compatibility route is exercised without invoking its real model.
        return SimpleNamespace(_run_llm_cli=lambda prompt, is_noedit: json.dumps({"guidance": NEW_GUIDANCE}))

    def read(owner, repo, number):
        assert (owner, repo, number) == ("outliner-online", "auto-coder", 2971)
        return {"number": number, "body": body, "updated_at": updated, "state": "closed" if selection == "closed" else "open", "labels": [{"name": "review-ready"}]}

    def write(owner, repo, number, **fields):
        nonlocal body, updated
        assert set(fields) == {"body"}
        writes.append(fields)
        body, updated = fields["body"], "v2"

    def api_for(repository, **kwargs):
        assert repository == "outliner-online/auto-coder"
        assert kwargs["required_permissions"] in ({"issues": "read"}, {"issues": "write"})
        return SimpleNamespace(issues=SimpleNamespace(get=read, update=write))

    monkeypatch.setattr(codex_client, "CodexClient", Provider)
    monkeypatch.setattr(cli_helpers, "create_adversarial_validation_backend_manager", old_route)
    monkeypatch.setattr(worker_management_bridge, "observe_controller_artifact", lambda: SimpleNamespace(process_run_id="run"))
    monkeypatch.setenv("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION", "1")
    github = SimpleNamespace(api_for=api_for, _issue_read_mutation=lambda repository: nullcontext())
    identity = BridgeIdentity("outliner-online/auto-coder", "release", "gen", tmp_path / "worker.sock", tmp_path, "digest")
    findings = "Use 18 shards."
    authorization = GuidanceAuthorization("a" * 32, "b" * 64, 2971, digest(BODY), digest(findings), int(time.time()) + 600)
    if maintenance:
        (tmp_path / "supervisor").mkdir()
        bridge = ReleaseMaintenanceBridge(identity, github, authorization)
    else:
        bridge = WorkerManagementBridge(identity, SimpleNamespace(github=github, is_draining=False))
    if selection == "multiple_providers":
        from auto_coder.backend_provider_manager import BackendProviderManager

        monkeypatch.setattr(BackendProviderManager, "get_provider_count", lambda self, name: 2)
    payload = {
        "operation_id": authorization.operation_id,
        "number": 2971,
        "expected_body_sha256": digest(BODY),
        "findings": findings,
        "expires_at": int(time.time()) + 60,
        "repository": identity.repository,
        "channel": "release",
        "expected_process_run_id": "run",
        "expected_deployment_generation": "gen",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bridge.app), base_url="http://fixture") as client:
        for damage in ({"repository": "other/repo"}, {"expected_process_run_id": "stale"}, {"expected_deployment_generation": "old"}):
            assert (await client.post(PATH, json={**payload, **damage})).status_code == 409
        assert constructions == []
        if selection == "stale_body":
            body = BODY + "\nHuman edit.\n"
        assert (await client.post(PATH, json=payload)).status_code == 202
        bridge.issue_guidance.queue.step()
        receipt = (await client.get(PATH + "/" + authorization.operation_id)).json()
        assert writes == []
        if selection in {"codex", "alias", "absent", "changed_revision"}:
            assert receipt["status"] == "PROPOSED"
            publication = {key: payload[key] for key in ("operation_id", "repository", "channel", "expected_process_run_id", "expected_deployment_generation")}
            publication.update(candidate_sha256=receipt["proposed_body_sha256"], expires_at=int(time.time()) + 15)
            assert (await client.post(PATH + "/publish", json={**publication, "candidate_sha256": "0" * 64})).status_code == 409
            if selection == "changed_revision":
                updated = "human-revision"
                assert (await client.post(PATH + "/publish", json=publication)).json()["status"] == "CONFLICT"
                assert body == BODY and writes == []
            else:
                assert (await client.post(PATH + "/publish", json=publication)).json()["status"] == "SAVED"
                assert body == BODY.replace("Read the 12-shard cap.", NEW_GUIDANCE)
                assert len(writes) == 1
        elif selection in {"closed", "stale_body"}:
            assert receipt["status"] == "CONFLICT"
            assert receipt["reason"] == "issue_eligibility_or_version_changed"
        else:
            assert receipt["status"] == "FAILED"
            assert receipt["reason"] == "prepublication_check_or_generation_failed"
            assert body == BODY
    assert legacy == (["issue"] if selection == "absent" else [])
    assert len(calls) == (1 if selection in {"codex", "alias", "unavailable", "quota_unavailable", "bad_output", "changed_revision"} else 0)
    if calls:
        assert calls[0][1] is True
        assert constructions == [{"backend_name": "guidance-codex" if selection == "alias" else "codex", "api_key": None, "base_url": None, "openai_api_key": None, "openai_base_url": None, "use_noedit_options": True, "capture_final_message": True}]


def test_selector_round_trip_and_unaffected_routes(configured, tmp_path):
    with active_repo_context("outliner-online/auto-coder"):
        config = get_llm_config()
        assert config.backend_issue_guidance_correction == "codex"
        assert config.backend_order == ["muse"]
        assert config.backend_for_noedit_order == ["muse"]
        assert cli_helpers._resolve_adversarial_validation_candidate_route("issue", config) == ["muse"]
        assert cli_helpers._resolve_adversarial_validation_candidate_route("pr", config) == []
        saved = tmp_path / "saved.toml"
        config.save_to_file(str(saved))
        assert LLMBackendConfiguration.load_from_file(str(saved)).backend_issue_guidance_correction == "codex"
    assert get_llm_config(repo_name="other/repo").backend_issue_guidance_correction is None


@pytest.mark.parametrize("value", [None, "codex", {}, {"backend": ""}, {"backend": 123}, {"backend": ["codex"]}, {"backend": "codex", "order": ["muse"]}])
def test_invalid_selector_never_defaults(value):
    with pytest.raises(ValueError, match="requires exactly one nonempty backend string"):
        LLMBackendConfiguration.load_from_dict({"backend_issue_guidance_correction": value})
