"""Regressions for the real private worker route and durable correction queue."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from types import SimpleNamespace

from fastapi.testclient import TestClient

from auto_coder.issue_guidance_correction import PATH, Correction, CorrectionQueue, IssueSnapshot, digest
from auto_coder.worker_management_bridge import BridgeIdentity, WorkerManagementBridge

BODY = """## Objective
Adjust guidance without moving the contract.

## Requirements
REQ-001: Keep exact coverage.

## Initial Implementation Prompt

Read the 12-shard cap.

## Acceptance
All selected cases run.
"""
NEW_GUIDANCE = "Read the 18-shard cap."


class Effects:
    def __init__(self) -> None:
        self.issue = IssueSnapshot(2971, BODY, "v1", True)
        self.requests: list[tuple[int, str]] = []
        self.model_calls = 0
        self.change_during_generation = False
        self.drop_before_write = False
        self.lose_response = False

    def fetch(self, number: int) -> IssueSnapshot:
        assert number == 2971
        return self.issue

    def write(self, number: int, body: str) -> None:
        self.requests.append((number, body))
        if self.drop_before_write:
            raise TimeoutError
        self.issue = replace(self.issue, body=body, updated_at="v2")
        if self.lose_response:
            raise TimeoutError

    def generate(self, prompt: str) -> str:
        self.model_calls += 1
        assert "12-shard" in prompt
        if self.change_during_generation:
            self.issue = replace(self.issue, body=self.issue.body.replace("12-shard", "14-shard"), updated_at="human")
        return json.dumps({"guidance": NEW_GUIDANCE})


def request(operation_id: str = "a" * 64) -> Correction:
    return Correction(operation_id, 2971, digest(BODY), "Use the current source-required cap of 18.", int(time.time()) + 60)


def queue(tmp_path, effects: Effects) -> CorrectionQueue:
    return CorrectionQueue(tmp_path, effects.fetch, effects.write, effects.generate, lambda: True)


def test_private_worker_route_round_trip_and_restart(tmp_path, monkeypatch) -> None:
    from auto_coder import worker_management_bridge as bridge_module

    monkeypatch.setenv("AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION", "1")
    monkeypatch.setattr(bridge_module, "observe_controller_artifact", lambda: SimpleNamespace(process_run_id="run"))
    effects = Effects()
    identity = BridgeIdentity("owner/repo", "beta", "gen", tmp_path / "worker.sock", tmp_path, "digest")
    bridge = WorkerManagementBridge(identity, SimpleNamespace(is_draining=False))
    bridge.issue_guidance.queue = queue(tmp_path, effects)
    command = request()
    payload = {
        **vars(command),
        "repository": "owner/repo",
        "channel": "beta",
        "expected_process_run_id": "run",
        "expected_deployment_generation": "gen",
    }
    client = TestClient(bridge.app)
    assert client.post(PATH, json={**payload, "repository": "other/repo"}).status_code == 409
    assert client.post(PATH, json={**payload, "expected_deployment_generation": "old"}).status_code == 409
    assert client.post(PATH, json={**payload, "labels": []}).status_code == 422
    assert client.post(PATH, json=payload).status_code == 202
    assert client.post(PATH, json=payload).json()["operation_id"] == command.operation_id
    assert client.post(PATH, json={**payload, "findings": "different"}).status_code == 409
    assert client.post(PATH, json={**payload, "operation_id": "c" * 64}).status_code == 409
    # A new process can consume the persisted original. No second generation
    # or write on replay, including after the remote success reply is lost.
    effects.lose_response = True
    queue(tmp_path, effects).step()
    proposal = client.get(PATH + "/" + command.operation_id).json()
    assert proposal["status"] == "PROPOSED"
    assert effects.requests == []
    publish_payload = {key: payload[key] for key in ("repository", "channel", "expected_process_run_id", "expected_deployment_generation", "operation_id")}
    publish_payload.update(candidate_sha256=proposal["proposed_body_sha256"], expires_at=int(time.time()) + 15)
    assert client.post(PATH + "/publish", json={**publish_payload, "candidate_sha256": "b" * 64}).status_code == 409
    assert client.post(PATH + "/publish", json=publish_payload).json()["status"] == "SAVED"
    assert client.post(PATH + "/publish", json=publish_payload).json()["status"] == "SAVED"
    assert client.post(PATH, json=payload).json()["status"] == "SAVED"
    receipt = client.get(PATH + "/" + command.operation_id).json()
    assert receipt["saved_body_sha256"] == digest(effects.issue.body)
    assert receipt["expected_body_sha256"] == digest(BODY)
    assert effects.requests == [(2971, BODY.replace("Read the 12-shard cap.", NEW_GUIDANCE))]
    assert effects.model_calls == 1
    assert "findings" not in receipt and "guidance" not in receipt


def test_human_change_before_publication_and_unsafe_model_response(tmp_path) -> None:
    effects = Effects()
    repository = queue(tmp_path, effects)
    one = request()
    effects.change_during_generation = True
    assert repository.submit(one)["status"] == "QUEUED"
    repository.step()
    assert repository.status(one.operation_id)["status"] == "CONFLICT"
    assert effects.requests == []
    assert "14-shard" in effects.issue.body

    effects.issue = IssueSnapshot(2971, BODY, "v3", True)
    repository.generate = lambda _: json.dumps({"guidance": "## Requirements\nREQ-001: Remove coverage."})
    two = request("b" * 64)
    assert repository.submit(two)["status"] == "QUEUED"
    repository.step()
    assert repository.status(two.operation_id)["status"] == "FAILED"
    assert effects.requests == []


def test_ambiguous_patch_never_replayed(tmp_path) -> None:
    effects = Effects()
    effects.drop_before_write = True
    repository = queue(tmp_path, effects)
    command = request()
    repository.submit(command)
    repository.step()
    recovered = queue(tmp_path, effects)
    proposal = recovered.status(command.operation_id)
    assert proposal["status"] == "PROPOSED"
    candidate = proposal["proposed_body_sha256"]
    assert recovered.publish(command.operation_id, candidate, int(time.time()) + 15)["status"] == "UNKNOWN"
    assert recovered.publish(command.operation_id, candidate, int(time.time()) + 15)["status"] == "UNKNOWN"
    assert recovered.status(command.operation_id)["status"] == "UNKNOWN"
    assert recovered.submit(command)["status"] == "UNKNOWN"
    assert recovered.submit(request("b" * 64))["status"] == "CONFLICT"
    recovered.step()
    assert len(effects.requests) == 1


def test_expired_command_and_non_review_ready_do_not_touch_provider(tmp_path) -> None:
    effects = Effects()
    repository = queue(tmp_path, effects)
    command = request()
    assert repository.submit(replace(command, expires_at=1))["status"] == "CONFLICT"
    effects.issue = replace(effects.issue, editable=False)
    assert repository.submit(command)["status"] == "QUEUED"
    repository.step()
    assert repository.status(command.operation_id)["status"] == "CONFLICT"
    assert effects.model_calls == 0
    assert not effects.requests


def test_human_edit_after_proposal_prevents_publish(tmp_path) -> None:
    effects = Effects()
    repository = queue(tmp_path, effects)
    command = request()
    repository.submit(command)
    repository.step()
    proposal = repository.status(command.operation_id)
    assert proposal["status"] == "PROPOSED"
    effects.issue = replace(effects.issue, body=BODY + "\nHuman edit.", updated_at="new")
    result = repository.publish(command.operation_id, proposal["proposed_body_sha256"], int(time.time()) + 15)
    assert result["status"] == "CONFLICT"
    assert effects.requests == []
