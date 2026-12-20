"""Selective recovery keeps controller App credentials at the native boundary."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from auto_coder.ci_cancellation_recovery import CancellationRecoveryStore, RecoveryPolicy, recover_cancelled_jobs
from auto_coder.github_controller_auth import ControllerAuthError, ControllerCredential, ControllerIdentity
from auto_coder.github_request_governor import GitHubRequestGovernor
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_request_outcome import configure_github_request_boundary
from tests.test_ci_cancellation_recovery import HEAD, REPOSITORY, WORKFLOW_PATH, NativeAPI


@dataclass
class RenewingApp:
    selections: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    deny_permission: str = ""

    def credential_for(self, repository, permissions):
        self.selections.append((repository, dict(permissions)))
        if permissions.get("actions") == self.deny_permission:
            raise ControllerAuthError("installation-token", "permission_denied")
        return ControllerCredential(
            f"controller-installation-{len(self.selections)}",
            "app",
            repository=repository,
            permissions=tuple(sorted(permissions.items())),
            app_id=17,
            installation_id=23,
            snapshot_id=str(len(self.selections)),
        )

    def identity_for(self, repository):
        return ControllerIdentity("controller[bot]", app_id=17)

    def invalidate(self, credential):
        return None


class RecordingGovernor(GitHubRequestGovernor):
    def __init__(self, path):
        super().__init__(store_path=path)
        self.blocking_mutations = 0
        self.mutation_admissions = 0
        self.refuse_mutations = False

    def admit_blocking(self, context):
        if context.kind == "mutation":
            self.blocking_mutations += 1
        return super().admit_blocking(context)

    def admit(self, context, announce_deferral=True):
        if context.kind == "mutation":
            self.mutation_admissions += 1
            if self.refuse_mutations:
                return False
        return super().admit(context, announce_deferral)


@dataclass
class ManagedRecovery:
    provider: RenewingApp
    client: GitHubClient
    native: NativeAPI
    database: Path
    sent: list[tuple[str, str, str]] = field(default_factory=list)

    def run(self):
        return recover_cancelled_jobs(
            self.client,
            REPOSITORY,
            7,
            HEAD,
            (RecoveryPolicy(WORKFLOW_PATH, ("Test A",)),),
            store=CancellationRecoveryStore(self.database),
        )


@pytest.fixture
def managed_recovery(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".cache").mkdir()
    monkeypatch.setenv("GH_TOKEN", "unrelated-personal-credential")
    monkeypatch.setenv("GITHUB_TOKEN", "unrelated-personal-credential")
    provider = RenewingApp()
    native = NativeAPI(roots=("cancelled", "success"))
    native.run["conclusion"] = "cancelled"
    native.jobs = [native.jobs[0], native.jobs[2]]
    fixture = ManagedRecovery(provider, GitHubClient(auth_provider=provider, repository=REPOSITORY), native, tmp_path / "claims.sqlite3")

    def raw_client_forbidden(*args, **kwargs):
        raise AssertionError("Cancellation recovery must retain the managed repository client")

    def wire(_transport, request):
        authorization = request.headers.get("Authorization", "")
        fixture.sent.append((request.method, request.url.path, authorization))
        # A prepared write keeps its own credential across the last read-only
        # identity proof. Never substitute the credential of that later GET.
        index = int(authorization.removeprefix("Bearer controller-installation-"))
        if not 1 <= index <= len(provider.selections) or (request.method == "POST") != (provider.selections[index - 1][1].get("actions") == "write"):
            return httpx.Response(401, json={"message": "Wrong controller credential"}, request=request)
        query = {key: int(value) if key in {"page", "per_page"} else value for key, value in request.url.params.items()}
        data = json.loads(request.read()) if request.method == "POST" else None
        payload = native(request.url.path, verb=request.method, query=query, data=data)
        return httpx.Response(201 if request.method == "POST" else 200, json=payload, headers={"Cache-Control": "no-store"}, request=request)

    monkeypatch.setattr("auto_coder.ci_cancellation_recovery.get_ghapi_client", raw_client_forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
    configure_github_request_boundary()
    try:
        yield fixture
    finally:
        configure_github_request_boundary()


@pytest.mark.parametrize("with_governor", [False, True])
def test_recovery_renews_controller_credentials_for_reads_and_selective_post(managed_recovery, tmp_path, with_governor):
    fixture = managed_recovery
    governor = RecordingGovernor(tmp_path / "governor.sqlite3") if with_governor else None
    observed = []
    if governor is not None:
        configure_github_request_boundary(governor.admit_blocking, governor.observe)
    else:
        configure_github_request_boundary(lambda context: True, observed.append)
    try:
        result = fixture.run()
        assert result.status == "accepted"
        assert result.job_id == 1
        assert fixture.native.posts == [(f"/repos/{REPOSITORY}/actions/jobs/1/rerun", {"enable_debug_logging": False})]
        assert fixture.client.token == ""
        assert len(fixture.provider.selections) == len(fixture.sent)
        assert len(fixture.sent) > 4
        assert {authorization for _, _, authorization in fixture.sent} == {f"Bearer controller-installation-{i + 1}" for i in range(len(fixture.sent))}
        for method, path, authorization in fixture.sent:
            index = int(authorization.removeprefix("Bearer controller-installation-"))
            repository, permissions = fixture.provider.selections[index - 1]
            assert repository == REPOSITORY
            if method == "POST":
                assert permissions == {"actions": "write"}
            elif path.endswith("/pulls/7"):
                assert permissions in ({"pull_requests": "read"}, {"actions": "read", "pull_requests": "read"})
            else:
                assert permissions == {"actions": "read", "pull_requests": "read"}
        assert [method for method, _, _ in fixture.sent].count("POST") == 1
        assert fixture.sent[-2][:2] == ("GET", f"/repos/{REPOSITORY}/pulls/7")
        assert int(fixture.sent[-2][2].split("-")[-1]) > int(fixture.sent[-1][2].split("-")[-1])
        if governor is not None:
            assert governor.blocking_mutations == 0
            assert governor.mutation_admissions == 1
        else:
            assert [outcome.context.method for outcome in observed].count("POST") == 1
    finally:
        if governor is not None:
            governor.close()


@pytest.mark.parametrize("permission", ["read", "write"])
def test_controller_permission_failure_never_falls_back_to_personal_identity(managed_recovery, permission):
    fixture = managed_recovery
    fixture.provider.deny_permission = permission
    result = fixture.run()
    assert result.status != "accepted"
    assert fixture.native.posts == []
    assert all(method == "GET" and authorization.startswith("Bearer controller-installation-") for method, _, authorization in fixture.sent)
    assert fixture.provider.selections[-1] == (REPOSITORY, {"actions": "write"} if permission == "write" else {"actions": "read", "pull_requests": "read"})
    assert result.status == "deferred"
    if permission == "write":
        assert result.reason == "repository_credential_unavailable"
    fixture.provider.deny_permission = ""
    recovered = fixture.run()
    assert recovered.status == "accepted"
    assert recovered.claim_id != result.claim_id
    assert len(fixture.native.posts) == 1


def test_nonblocking_admission_refusal_releases_claim_for_fresh_managed_retry(managed_recovery, tmp_path):
    fixture = managed_recovery
    governor = RecordingGovernor(tmp_path / "governor.sqlite3")
    governor.refuse_mutations = True
    configure_github_request_boundary(governor.admit_blocking, governor.observe)
    try:
        first = fixture.run()
        assert (first.status, first.reason) == ("deferred", "github_request_not_sent")
        assert fixture.native.posts == []
        governor.refuse_mutations = False
        second = fixture.run()
        assert second.status == "accepted"
        assert second.claim_id != first.claim_id
        assert governor.blocking_mutations == 0
        assert governor.mutation_admissions == 2
        assert len(fixture.native.posts) == 1
        posts = [authorization for method, _, authorization in fixture.sent if method == "POST"]
        last_write = max(index for index, (_, permissions) in enumerate(fixture.provider.selections, 1) if permissions == {"actions": "write"})
        assert posts == [f"Bearer controller-installation-{last_write}"]
    finally:
        governor.close()


@pytest.mark.parametrize("change", ["advance_head", "earlier_attempt", "pause"])
def test_change_while_minting_installation_write_credential_refuses_unsent_rerun(managed_recovery, monkeypatch, change):
    fixture = managed_recovery
    original = fixture.provider.credential_for

    def select(repository, permissions):
        credential = original(repository, permissions)
        if permissions == {"actions": "write"}:
            if change == "earlier_attempt":
                fixture.native.extra_runs.append(dict(fixture.native.run, id=99, run_number=3, run_attempt=2, status="in_progress", conclusion=None))
            elif change == "pause":
                fixture.native.metadata["labels"] = [{"name": "pending"}]
            else:
                fixture.native.metadata["head"]["sha"] = "next-head"
        return credential

    monkeypatch.setattr(fixture.provider, "credential_for", select)
    first = fixture.run()
    assert first.status == ("paused" if change == "pause" else "deferred")
    assert first.claim_id and not fixture.native.posts
    assert all(method == "GET" for method, _, _ in fixture.sent)
    monkeypatch.setattr(fixture.provider, "credential_for", original)
    fixture.native.metadata["head"]["sha"] = HEAD
    fixture.native.metadata["labels"] = []
    fixture.native.extra_runs.clear()
    second = fixture.run()
    assert second.status == "accepted" and second.claim_id != first.claim_id
    assert len(fixture.native.posts) == 1


def test_accepted_invalidation_during_governor_admission_prevents_wire_send(managed_recovery):
    from auto_coder.github_ci_observer import accept_and_fence_ci_delivery

    fixture = managed_recovery

    def admit(context):
        if context.kind == "mutation":
            assert accept_and_fence_ci_delivery(lambda: True, "intervening CI delivery")
        return True

    configure_github_request_boundary(admit)
    first = fixture.run()
    assert (first.status, first.reason) == ("deferred", "ci_observation_invalidated")
    assert first.claim_id and not fixture.native.posts
    configure_github_request_boundary()
    assert fixture.run().status == "accepted"
    assert len(fixture.native.posts) == 1
