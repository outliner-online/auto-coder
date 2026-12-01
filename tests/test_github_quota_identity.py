"""Quota attribution uses existing authentication evidence and never adds API calls."""

import hashlib
import json
from collections import OrderedDict
from dataclasses import FrozenInstanceError, asdict
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from auto_coder import github_quota_identity as quota
from auto_coder.github_app_reviewer import GitHubAppReviewer, ReviewerAppConfig
from auto_coder.github_controller_auth import select_controller_auth
from auto_coder.util.github_request_outcome import configure_github_request_boundary


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    monkeypatch.setattr(quota, "_registry", OrderedDict())
    configure_github_request_boundary()
    yield
    configure_github_request_boundary()


def test_unknown_tokens_are_distinct_local_labels_without_credential_material():
    first = quota.quota_identity_for("Bearer credential-one")
    same = quota.quota_identity_for("token credential-one")
    second = quota.quota_identity_for("Bearer credential-two")
    assert first == same
    assert first.quota_key != second.quota_key
    assert first.quota_key.startswith("unknown:")
    assert first.attribution == "unknown"
    assert first.app_id is first.account_id is first.installation_id is None
    exported = json.dumps(asdict(first))
    assert "credential-one" not in exported
    assert hashlib.sha256(b"credential-one").hexdigest() not in exported
    assert quota.quota_identity_for(None).attribution == "unauthenticated"
    with pytest.raises(FrozenInstanceError):
        first.quota_key = "changed"


def test_same_user_tokens_share_a_bucket_only_after_observed_identity():
    first = quota.observe_user_identity("Bearer first-pat", "https://api.github.com", 42)
    second = quota.observe_user_identity("token oauth-user-token", "https://api.github.com", 42)
    assert first.quota_key == second.quota_key == "user:42"
    assert first.attribution == second.attribution == "known"
    assert first.credential_role == "personal"
    assert quota.quota_identity_for("Bearer first-pat", "https://API.GITHUB.COM:443/") == first
    foreign = quota.quota_identity_for("Bearer first-pat", "https://github.example.test/api/v3")
    assert foreign.attribution == "unknown"
    assert foreign.quota_key != first.quota_key


@pytest.mark.parametrize("account_id", [None, True, 0, -1, "42"])
def test_invalid_user_evidence_cannot_claim_known_quota(account_id):
    initial = quota.quota_identity_for("Bearer unresolved")
    assert quota.observe_user_identity("Bearer unresolved", "https://api.github.com", account_id) == initial
    assert quota.quota_identity_for("Bearer unresolved").attribution == "unknown"


def test_bounded_registry_eviction_only_loses_attribution(monkeypatch):
    monkeypatch.setattr(quota, "_MAX_CREDENTIALS", 2)
    quota.register_app_quota_identity("old", 101, "controller", "https://api.github.com", 501)
    quota.register_app_quota_identity("new", 101, "controller", "https://api.github.com", 501)
    quota.register_app_quota_identity("other", 102, "reviewer", "https://api.github.com", 502)
    assert len(quota._registry) == 2
    assert quota.quota_identity_for("Bearer new").quota_key == "app_installation:101:501"
    assert quota.quota_identity_for("Bearer other").quota_key == "app_installation:102:502"
    assert quota.quota_identity_for("Bearer old").attribution == "unknown"
    assert len(quota._registry) == 2


def test_personal_controller_uses_existing_user_lookup_once(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert quota.quota_identity_for(request.headers["Authorization"]).credential_role == "controller"
        return httpx.Response(200, json={"id": 42, "login": "person"})

    provider = select_controller_auth("owner/project", home=tmp_path, provided_token="personal-fixture-token", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert calls == []
    assert provider.credential_for("owner/project", {}).token == "personal-fixture-token"
    assert quota.quota_identity_for("Bearer personal-fixture-token").attribution == "unknown"
    assert calls == []
    assert provider.identity_for("owner/project").account_id == 42
    assert provider.identity_for("owner/project").account_id == 42
    assert calls == ["/user"]
    identity = quota.quota_identity_for("Bearer personal-fixture-token")
    assert (identity.quota_key, identity.credential_role, identity.account_id) == ("user:42", "controller", 42)


def private_key(path: Path) -> None:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def test_controller_app_refresh_scope_and_verification_keep_one_installation_bucket(tmp_path):
    pem = tmp_path / "controller.pem"
    private_key(pem)
    config = tmp_path / "config.toml"
    config.write_text(f'[github-app-auto-coder-controller]\napp_id = 101\nprivate_key_path = "{pem}"\n')
    now = [1_800_000_000.0]
    minted = []
    seen = []

    def handler(request):
        identity = quota.quota_identity_for(request.headers["Authorization"])
        seen.append((request.url.path, identity.quota_key, identity.credential_role))
        if request.url.path == "/app":
            assert identity.quota_key == "app_jwt:101"
            return httpx.Response(200, json={"id": 101, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            assert identity.quota_key == "app_jwt:101"
            return httpx.Response(200, json={"id": 501})
        if request.url.path.endswith("/access_tokens"):
            assert identity.quota_key == "app_jwt:101"
            token = f"installation-token-{len(minted) + 1}"
            minted.append(token)
            return httpx.Response(201, json={"token": token, "expires_at": datetime.fromtimestamp(now[0] + 120, timezone.utc).isoformat(), "permissions": json.loads(request.read())["permissions"]})
        assert request.url.path == "/installation/repositories"
        assert identity.quota_key == "app_installation:101:501"
        return httpx.Response(200, json={"total_count": 1, "repositories": [{"full_name": "owner/project"}]})

    provider = select_controller_auth("owner/project", config_path=config, home=tmp_path, client=httpx.Client(transport=httpx.MockTransport(handler)), clock=lambda: now[0])
    first = provider.credential_for("owner/project", {"issues": "read"})
    assert provider.credential_for("owner/project", {"issues": "read"}) is first
    assert len(seen) == 4
    now[0] += 61
    second = provider.credential_for("owner/project", {"issues": "read"})
    third = provider.credential_for("owner/project", {"pull_requests": "write"})
    assert len(seen) == 12
    assert len({first.token, second.token, third.token}) == 3
    assert {quota.quota_identity_for(f"Bearer {token}").quota_key for token in minted} == {"app_installation:101:501"}
    assert {role for _, _, role in seen} == {"controller"}
    quota._registry.clear()
    assert provider.credential_for("owner/project", {"pull_requests": "write"}) is third
    assert quota.quota_identity_for(f"Bearer {third.token}").quota_key == "app_installation:101:501"
    assert len(seen) == 12


def test_reviewer_refresh_permissions_and_repositories_share_installation_quota(tmp_path):
    pem = tmp_path / "reviewer.pem"
    private_key(pem)
    now = [1_800_000_000.0]
    calls = []
    minted = []

    def handler(request):
        calls.append(request.url.path)
        identity = quota.quota_identity_for(request.headers["Authorization"], "https://api.github.test")
        assert (identity.quota_key, identity.credential_role) == ("app_jwt:202", "reviewer")
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 502})
        assert request.url.path == "/app/installations/502/access_tokens"
        token = f"reviewer-token-{len(minted) + 1}"
        minted.append(token)
        return httpx.Response(201, json={"token": token, "expires_at": datetime.fromtimestamp(now[0] + 120, timezone.utc).isoformat()})

    reviewer = GitHubAppReviewer(ReviewerAppConfig("202", private_key_path=pem), api_url="https://api.github.test", client=httpx.Client(transport=httpx.MockTransport(handler)), clock=lambda: now[0])
    permissions = frozenset({("pull_requests", "write")})
    first = reviewer._installation_token("owner/first", permissions)
    assert reviewer._installation_token("owner/first", permissions) == first
    assert len(calls) == 2
    second = reviewer._installation_token("owner/second", frozenset({("issues", "write")}))
    now[0] += 61
    third = reviewer._installation_token("owner/first", permissions)
    assert len(calls) == 6
    assert len({first, second, third}) == 3
    for token in minted:
        identity = quota.quota_identity_for(f"Bearer {token}", "https://api.github.test")
        assert (identity.quota_key, identity.credential_role, identity.installation_id) == ("app_installation:202:502", "reviewer", 502)
    quota._registry.clear()
    assert reviewer._installation_token("owner/first", permissions) == third
    assert quota.quota_identity_for(f"Bearer {third}", "https://api.github.test").quota_key == "app_installation:202:502"
    assert len(calls) == 6


def test_registry_failure_does_not_change_personal_authentication(tmp_path, monkeypatch):
    def broken_key(*args):
        raise OSError("diagnostic failure")

    monkeypatch.setattr(quota, "_credential_key", broken_key)
    provider = select_controller_auth("owner/project", home=tmp_path, provided_token="unchanged-token", client=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"id": 42, "login": "person"}))))
    assert provider.credential_for("owner/project", {}).token == "unchanged-token"
    assert provider.identity_for("owner/project").account_id == 42
    assert quota.quota_identity_for("Bearer unchanged-token").attribution == "unknown"
