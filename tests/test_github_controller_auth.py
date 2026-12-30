import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from auto_coder.github_controller_auth import ControllerAuthError, select_controller_auth
from auto_coder.specification_repository import reuse_workflow_read_auth, workflow_repository_read_client
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_request_outcome import configure_github_request_boundary, instrument_github_client

REPO = "owner/project"


def key(path: Path) -> None:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def test_absent_config_preserves_personal_mode(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer secret-token"
        return httpx.Response(200, json={"login": "person", "id": 42})

    provider = select_controller_auth(REPO, provided_token="secret-token", home=tmp_path, client=httpx.Client(transport=httpx.MockTransport(handler)))
    credential = provider.credential_for(REPO, {})
    assert credential.mode == "personal"
    assert "secret-token" not in repr(credential)
    assert provider.identity_for(REPO).account_id == 42


@pytest.mark.parametrize("section", ["[github-app-auto-coder-controller]\n", "[github-app-auto-coder-controller]\napp_id = 0\n"])
def test_present_invalid_config_never_falls_back(tmp_path: Path, section: str) -> None:
    config = tmp_path / ".auto-coder" / "config.toml"
    config.parent.mkdir()
    config.write_text(section)
    with pytest.raises(ControllerAuthError, match="configuration"):
        select_controller_auth(REPO, provided_token="must-not-win", home=tmp_path)


@pytest.mark.parametrize("invalid_location", ["global", "override"])
def test_invalid_config_encoding_is_sanitized_without_fallback(tmp_path: Path, invalid_location: str) -> None:
    config_root = tmp_path / ".auto-coder"
    global_config = config_root / "config.toml"
    global_config.parent.mkdir()
    global_config.write_text("")
    invalid_config = global_config
    if invalid_location == "override":
        invalid_config = config_root / "owner" / "project" / "config.toml"
        invalid_config.parent.mkdir(parents=True)
    invalid_config.write_bytes(b"\xff\xfePRIVATE-CONFIG-SENTINEL")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"login": "fallback", "id": 1})

    with pytest.raises(ControllerAuthError) as captured:
        select_controller_auth(
            REPO,
            provided_token="must-not-win",
            home=tmp_path,
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
    error = captured.value
    assert error.stage == "configuration"
    assert error.category == "unreadable_or_malformed"
    assert "PRIVATE-CONFIG-SENTINEL" not in str(error)
    assert error.__context__ is None
    assert error.__cause__ is None
    assert requests == []


def test_app_verifies_identity_scope_renews_and_raced_invalidation(tmp_path: Path) -> None:
    key_path = tmp_path / "controller.pem"
    key(key_path)
    config = tmp_path / "config.toml"
    config.write_text(f'[github-app-auto-coder-controller]\napp_id = 123\nprivate_key_path = "{key_path}"\n')
    now = [1_800_000_000.0]
    minted = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/controller[bot]":
            assert request.headers["Authorization"] == "Bearer token-1"
            return httpx.Response(200, json={"login": "controller[bot]", "id": 98765})
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path == "/repos/owner/project/installation":
            return httpx.Response(200, json={"id": 456})
        if request.url.path.endswith("/access_tokens"):
            minted[0] += 1
            assert request.read().decode().find('"repositories":["project"]') >= 0
            expiry = datetime.fromtimestamp(now[0] + 120, timezone.utc).isoformat()
            return httpx.Response(200, json={"token": f"token-{minted[0]}", "expires_at": expiry, "permissions": {"issues": "write"}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]})
        raise AssertionError(request.url)

    provider = select_controller_auth(REPO, config_path=config, home=tmp_path, clock=lambda: now[0], client=httpx.Client(transport=httpx.MockTransport(handler)))
    first = provider.credential_for(REPO, {"issues": "write"})
    identity = provider.identity_for(REPO)
    assert (identity.login, identity.account_id, identity.app_id) == ("controller[bot]", 98765, 123)
    now[0] += 61
    second = provider.credential_for(REPO, {"issues": "write"})
    assert (first.token, second.token) == ("token-1", "token-2")
    assert first.authority_key == second.authority_key
    provider.invalidate(first)
    assert provider.credential_for(REPO, {"issues": "write"}) is second


def test_app_rejects_mismatched_first_identity_before_mint(tmp_path: Path) -> None:
    key_path = tmp_path / "controller.pem"
    key(key_path)
    config = tmp_path / "config.toml"
    config.write_text(f'[github-app-auto-coder-controller]\napp_id = 123\nprivate_key_path = "{key_path}"\n')
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"id": 999, "slug": "wrong"})

    provider = select_controller_auth(REPO, config_path=config, home=tmp_path, client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ControllerAuthError, match="app_identity"):
        provider.credential_for(REPO, {})
    assert paths == ["/app"]


def app_provider(tmp_path: Path, handler, clock=lambda: 1_800_000_000.0):
    key_path = tmp_path / "controller.pem"
    key(key_path)
    config = tmp_path / "config.toml"
    config.write_text(f'[github-app-auto-coder-controller]\napp_id = 123\nprivate_key_path = "{key_path}"\n')
    return select_controller_auth(REPO, config_path=config, home=tmp_path, clock=clock, client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.fixture
def scoped_app(tmp_path):
    """Real provider with recording, exclusively synthetic GitHub HTTP replies."""
    now = [1_800_000_000.0]
    requests = []
    scopes = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path == f"/repos/{REPO}/installation":
            return httpx.Response(200, json={"id": 456})
        if request.url.path.endswith("/access_tokens"):
            body = json.loads(request.content)
            assert body["repositories"] == ["project"]
            scopes.append(body["permissions"])
            return httpx.Response(201, json={"token": f"scoped-{len(scopes)}", "expires_at": datetime.fromtimestamp(now[0] + 3600, timezone.utc).isoformat(), "permissions": body["permissions"], "repository_selection": "selected", "repositories": [{"full_name": REPO}]})
        if request.url.path == "/users/controller[bot]":
            return httpx.Response(200, json={"login": "controller[bot]", "id": 98765})
        return httpx.Response(200, json={})

    return app_provider(tmp_path, handler, lambda: now[0]), now, requests, scopes, handler


def test_retained_client_alternating_scopes_reuses_exact_credentials(scoped_app):
    from auto_coder.util.gh_cache import GitHubClient

    provider, _, requests, scopes, _ = scoped_app
    client = GitHubClient(auth_provider=provider, repository=REPO)
    actions = {"actions": "read"}
    checks = {"checks": "read"}
    keys = set()
    for _ in range(98):
        keys.add(client.authority_key_for(REPO, required_permissions=actions))
        keys.add(client.authority_key_for(REPO, required_permissions=checks))
    assert len(keys) == 2
    assert scopes == [actions, checks]
    assert Counter(requests) == Counter({("GET", "/app"): 2, ("GET", f"/repos/{REPO}/installation"): 2, ("POST", "/app/installations/456/access_tokens"): 2})
    identity = provider.identity_for(REPO)
    assert (identity.login, identity.account_id, identity.app_id) == ("controller[bot]", 98765, 123)


def test_scope_cache_expiry_and_snapshot_invalidation_are_independent(scoped_app):
    provider, now, _, scopes, _ = scoped_app
    read = {"actions": "read"}
    write = {"actions": "write"}
    first = provider.credential_for(REPO, read)
    now[0] += 100
    other = provider.credential_for(REPO, write)
    empty = provider.credential_for(REPO, {})
    assert len({first.token, other.token, empty.token}) == 3
    provider.invalidate(first)
    replacement = provider.credential_for(REPO, read)
    provider.invalidate(first)
    assert provider.credential_for(REPO, read) is replacement
    assert provider.credential_for(REPO, write) is other
    assert provider.credential_for(REPO, {}) is empty
    now[0] += 3540  # Exactly 60 seconds remaining in the later snapshots.
    renewed = provider.credential_for(REPO, read)
    assert renewed.token != replacement.token
    assert renewed.permissions == replacement.permissions == (("actions", "read"),)
    assert renewed.authority_key == replacement.authority_key
    assert scopes == [read, write, {}, read, read]


def test_progression_read_selection_rechecks_configuration_and_renews_exact_scopes(scoped_app, tmp_path, monkeypatch):
    _, now, _, scopes, handler = scoped_app
    config_dir = Path.home() / ".auto-coder"
    config_dir.mkdir(exist_ok=True)
    global_config = config_dir / "config.toml"
    key_path = tmp_path / "controller.pem"
    override_key = tmp_path / "override.pem"
    key(key_path)
    key(override_key)
    global_config.write_text(f'[github-app-auto-coder-controller]\napp_id = 123\nprivate_key_path = "{key_path}"\n')
    override = config_dir / REPO / "config.toml"
    override.parent.mkdir(parents=True)
    fallback = []

    def personal_token():
        fallback.append("personal")
        return "fixture-personal"

    def recorded_transport(client, **kwargs):
        assert client is None
        return instrument_github_client(httpx.Client(transport=httpx.MockTransport(handler)), **kwargs)

    monkeypatch.setattr("auto_coder.github_controller_auth.time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr("auto_coder.github_controller_auth.get_github_token", personal_token)
    monkeypatch.setattr("auto_coder.github_controller_auth.instrument_github_client", recorded_transport)
    product = GitHubClient(repository="owner/product")
    read = {"contents": "read"}
    checks = {"checks": "read"}

    with reuse_workflow_read_auth():
        with workflow_repository_read_client(product, REPO) as reader:
            first = reader._credential_for(REPO, read)
            prior_checks = reader._credential_for(REPO, checks)
            with pytest.raises(RuntimeError, match="binding mismatch"):
                reader._credential_for("owner/product", read)
        with workflow_repository_read_client(product, REPO) as reader:
            assert reader._credential_for(REPO, read) is first
            now[0] += 3540
            renewed = reader._credential_for(REPO, read)
            assert renewed is not first and renewed.authority_key == first.authority_key
            reader._auth_provider.invalidate(first)
            assert reader._credential_for(REPO, read) is renewed
            reader._auth_provider.invalidate(prior_checks)

        override.write_text(f'[github-app-auto-coder-controller]\nprivate_key_path = "{override_key}"\n')
        with workflow_repository_read_client(product, REPO) as reader:
            overridden = reader._credential_for(REPO, read)
            assert overridden is not renewed
        # Replacing a key at the same configured path starts fresh App verification.
        key(override_key)
        with workflow_repository_read_client(product, REPO) as reader:
            assert reader._credential_for(REPO, read) is not overridden

        override.write_text('[github-app-auto-coder-controller]\nprivate_key_path = "/fixture\\u0000.pem"\n')
        with pytest.raises(ControllerAuthError, match="private_key/unavailable_or_invalid"):
            with workflow_repository_read_client(product, REPO) as reader:
                reader._credential_for(REPO, read)

        override.write_text("[github-app-auto-coder-controller]\napp_id = 0\n")
        with pytest.raises(ControllerAuthError, match="invalid_app_id"):
            with workflow_repository_read_client(product, REPO):
                pytest.fail("Invalid configuration must block selection")
        assert fallback == []
        override.unlink()
        global_config.unlink()
        with workflow_repository_read_client(product, REPO) as reader:
            assert reader._credential_for(REPO, read).mode == "personal"

    global_config.write_text(f'[github-app-auto-coder-controller]\napp_id = 123\nprivate_key_path = "{key_path}"\n')
    with reuse_workflow_read_auth(), workflow_repository_read_client(product, REPO) as reader:
        assert reader._credential_for(REPO, read) is not first
    assert fallback == ["personal"]
    assert scopes == [read, checks, read, read, read, read]


@pytest.mark.parametrize("state", ["cold", "warm", "expired"])
def test_scope_cache_and_auth_http_remain_governed_during_cooldown(scoped_app, tmp_path, monkeypatch, state):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.github_request_governor import GitHubRequestDeferred, GitHubRequestGovernor
    from auto_coder.util.gh_cache import GitHubClient
    from auto_coder.util.github_action import _check_github_actions_status
    from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, github_http_client, instrument_github_client

    provider, now, requests, scopes, handler = scoped_app
    client = GitHubClient(auth_provider=provider, repository=REPO)
    exact_scopes = [{"actions": "read"}, {"checks": "read"}]
    ci_scope = {"actions": "read", "checks": "read"}
    if state != "cold":
        for scope in exact_scopes + [ci_scope]:
            client.authority_key_for(REPO, required_permissions=scope)
    if state == "expired":
        now[0] += 3540  # Renewal is required at exactly 60 seconds remaining.
    initial_requests = list(requests)
    initial_credentials = dict(provider._credentials)
    governor = GitHubRequestGovernor(store_path=tmp_path / "governor.sqlite3", wall_time=lambda: now[0], monotonic=lambda: now[0])
    configure_github_request_boundary(governor.admit_blocking, governor.observe)

    def throttle(request):
        return httpx.Response(429, headers={"Retry-After": "600"}, json={"message": "rate limited"})

    try:
        with github_http_client(subsystem="synthetic-throttle", transport=httpx.MockTransport(throttle)) as trigger:
            assert trigger.get("https://api.github.com/synthetic-throttle").status_code == 429
        business = instrument_github_client(httpx.Client(transport=httpx.MockTransport(handler)), subsystem="synthetic-business")
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda *args, **kwargs: business)
        deadlines = []
        for scope in exact_scopes * 3:
            with pytest.raises(GitHubRequestDeferred) as deferred:
                client.api_for(REPO, required_permissions=scope)(f"/repos/{REPO}/actions/runs")
            assert deferred.value.reason == "rate_limit_cooldown"
            assert deferred.value.outcome.classification is GitHubApiOutcome.REFUSED
            assert deferred.value.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT
            deadlines.append(deferred.value.retry_at)
        # A never-cached scope keeps the same typed admission evidence too.
        with pytest.raises(GitHubRequestDeferred) as cold:
            client.authority_key_for(REPO, required_permissions={"issues": "read"})
        assert cold.value.reason == "rate_limit_cooldown"
        deadlines.append(cold.value.retry_at)
        if state != "warm":
            # The production CI caller must not turn checkout deferral into a
            # false credential rejection or proceed to CI evidence/effects.
            def unexpected_observation(*args, **kwargs):
                pytest.fail("CI observation must not start while credential checkout is pending")

            monkeypatch.setattr("auto_coder.util.github_action.observe_ci", unexpected_observation)
            with pytest.raises(GitHubRequestDeferred) as ci:
                _check_github_actions_status(REPO, {"number": 7, "head": {"sha": "exact-head"}}, AutomationConfig(), github_client=client)
            assert ci.value.reason == "rate_limit_cooldown"
            assert ci.value.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT
            deadlines.append(ci.value.retry_at)
        assert deadlines == [now[0] + 600] * len(deadlines)
        assert requests == initial_requests
        assert provider._credentials == initial_credentials
        assert scopes == (exact_scopes + [ci_scope] if state != "cold" else [])
    finally:
        configure_github_request_boundary()
        governor.close()


def test_contradictory_mint_scope_is_rejected_without_fallback(tmp_path: Path) -> None:
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(200, json={"token": "minted", "expires_at": "2027-01-15T08:02:00Z", "permissions": {}, "repository_selection": "selected", "repositories": [{"full_name": REPO}, {"full_name": "owner/other"}]})
        return httpx.Response(200, json={"total_count": 1, "repositories": [{"full_name": REPO}]})

    with pytest.raises(ControllerAuthError, match="contradictory"):
        app_provider(tmp_path, handler).credential_for(REPO, {})
    assert "/installation/repositories" not in paths


@pytest.mark.parametrize("repositories", [[{"full_name": REPO}, {"full_name": REPO}], [{"full_name": REPO}, {}]])
def test_incomplete_mint_requires_strict_complete_listing(tmp_path: Path, repositories) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(200, json={"token": "minted", "expires_at": "2027-01-15T08:02:00Z", "permissions": {}})
        return httpx.Response(200, json={"total_count": 1, "repositories": repositories})

    with pytest.raises(ControllerAuthError, match="broader_or_unproven"):
        app_provider(tmp_path, handler).credential_for(REPO, {})


def test_incomplete_mint_accepts_exact_listing_and_rechecks_expiry(tmp_path: Path) -> None:
    now = [1_800_000_000.0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        if request.url.path.endswith("/access_tokens"):
            expiry = datetime.fromtimestamp(now[0] + 61, timezone.utc).isoformat()
            return httpx.Response(200, json={"token": "minted", "expires_at": expiry, "permissions": {}})
        now[0] += 2
        return httpx.Response(200, json={"total_count": 1, "repositories": [{"full_name": REPO}]})

    with pytest.raises(ControllerAuthError, match="insufficient_lifetime"):
        app_provider(tmp_path, handler, lambda: now[0]).credential_for(REPO, {})


@pytest.mark.parametrize("bad_id", [True, 123.0])
def test_first_acquisition_rejects_non_integer_app_identity(tmp_path: Path, bad_id) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": bad_id, "slug": "controller"})

    with pytest.raises(ControllerAuthError, match="app_identity"):
        app_provider(tmp_path, handler).credential_for(REPO, {})


def test_rejects_boolean_installation_id(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        return httpx.Response(200, json={"id": True})

    with pytest.raises(ControllerAuthError, match="installation"):
        app_provider(tmp_path, handler).credential_for(REPO, {})


def test_sanitized_private_key_traceback(tmp_path: Path) -> None:
    import traceback

    key_path = tmp_path / "secret.pem"
    key_path.write_text("DISTINCTIVE-PRIVATE-KEY-SENTINEL")
    config = tmp_path / "config.toml"
    config.write_text(f'[github-app-auto-coder-controller]\napp_id = 123\nprivate_key_path = "{key_path}"\n')
    provider = select_controller_auth(REPO, config_path=config, home=tmp_path)
    try:
        provider.credential_for(REPO, {})
    except ControllerAuthError as error:
        rendered = "".join(traceback.format_exception(error))
        assert error.stage == "private_key"
        assert error.category == "unavailable_or_invalid"
        assert "DISTINCTIVE-PRIVATE-KEY-SENTINEL" not in rendered
        assert error.__cause__ is None
    else:
        raise AssertionError("invalid key unexpectedly accepted")


def test_concurrent_renewal_waits_and_shares_valid_snapshot(tmp_path: Path) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    now = [1_800_000_000.0]
    mint_count = [0]
    refresh_started = threading.Event()
    release_refresh = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        mint_count[0] += 1
        if mint_count[0] == 2:
            refresh_started.set()
            assert release_refresh.wait(2)
        expiry = datetime.fromtimestamp(now[0] + 120, timezone.utc).isoformat()
        return httpx.Response(200, json={"token": f"token-{mint_count[0]}", "expires_at": expiry, "permissions": {}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]})

    provider = app_provider(tmp_path, handler, lambda: now[0])
    provider.credential_for(REPO, {})
    now[0] += 61
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(provider.credential_for, REPO, {})
        assert refresh_started.wait(2)
        contender_entered = threading.Event()
        original_bound = provider._bound
        bound_calls = [0]
        bound_lock = threading.Lock()

        def observed_bound(repo_name):
            with bound_lock:
                bound_calls[0] += 1
                if bound_calls[0] == 1:
                    contender_entered.set()
            original_bound(repo_name)

        provider._bound = observed_bound
        second = executor.submit(provider.credential_for, REPO, {})
        assert contender_entered.wait(2)
        assert not second.done()
        release_refresh.set()
        first_result = first.result(timeout=2)
        second_result = second.result(timeout=2)
    assert first_result is second_result
    assert first_result.token == "token-2"
    assert mint_count == [2]


@pytest.mark.parametrize("contradiction_at", [1, 2])
def test_explicit_broad_selection_without_rows_never_falls_back(tmp_path: Path, contradiction_at: int) -> None:
    now = [1_800_000_000.0]
    mint_count = [0]
    listing_count = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        if request.url.path.endswith("/access_tokens"):
            mint_count[0] += 1
            expiry = datetime.fromtimestamp(now[0] + 120, timezone.utc).isoformat()
            if mint_count[0] == contradiction_at:
                return httpx.Response(200, json={"token": "broad", "expires_at": expiry, "permissions": {}, "repository_selection": "all"})
            return httpx.Response(200, json={"token": "exact", "expires_at": expiry, "permissions": {}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]})
        listing_count[0] += 1
        return httpx.Response(200, json={"total_count": 1, "repositories": [{"full_name": REPO}]})

    provider = app_provider(tmp_path, handler, lambda: now[0])
    if contradiction_at == 2:
        provider.credential_for(REPO, {})
        now[0] += 61
    with pytest.raises(ControllerAuthError, match="contradictory"):
        provider.credential_for(REPO, {})
    assert listing_count == [0]


@pytest.mark.parametrize("account_id", [True, 42.0])
def test_personal_identity_rejects_non_integer_account_id(tmp_path: Path, account_id) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"login": "person", "id": account_id})

    provider = select_controller_auth(REPO, provided_token="token", home=tmp_path, client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ControllerAuthError, match="personal_identity"):
        provider.identity_for(REPO)


def test_naive_expiry_is_rejected_and_aware_expiry_is_normalized(tmp_path: Path) -> None:
    expiry_values = ["2027-01-15T08:02:00", "2027-01-15T10:02:00+02:00"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        return httpx.Response(200, json={"token": "minted", "expires_at": expiry_values.pop(0), "permissions": {}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]})

    provider = app_provider(tmp_path, handler)
    with pytest.raises(ControllerAuthError, match="invalid_expiry"):
        provider.credential_for(REPO, {})
    credential = provider.credential_for(REPO, {})
    assert credential.expires_at == datetime(2027, 1, 15, 8, 2, tzinfo=timezone.utc)


def test_transport_failure_has_sanitized_exception_graph_and_log(tmp_path: Path) -> None:
    import io
    import traceback

    from loguru import logger

    sentinel = "token=DISTINCTIVE-TRANSPORT-SENTINEL"

    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(sentinel)

    output = io.StringIO()
    sink = logger.add(output, format="{message}", backtrace=True, diagnose=True)
    try:
        provider = app_provider(tmp_path, handler)
        with pytest.raises(ControllerAuthError) as captured:
            provider.credential_for(REPO, {})
        error = captured.value
        logger.opt(exception=error).error("controller authentication unavailable")
    finally:
        logger.remove(sink)
    assert error.stage == "github_api"
    assert error.__context__ is None
    assert error.__cause__ is None
    assert sentinel not in "".join(traceback.format_exception(error))
    assert sentinel not in output.getvalue()


@pytest.mark.parametrize("failure", ["http", "invalid_json", "non_object"])
def test_app_checkout_keeps_genuine_request_failures_sanitized(tmp_path, failure):
    from auto_coder.util.gh_cache import GitHubClient

    sentinel = "PRIVATE-HTTP-BODY-SENTINEL"
    sends = []

    def handler(request):
        sends.append(request.url.path)
        if failure == "http":
            return httpx.Response(401, json={"message": sentinel})
        if failure == "invalid_json":
            return httpx.Response(200, text=sentinel)
        return httpx.Response(200, json=[sentinel])

    provider = app_provider(tmp_path, handler)
    client = GitHubClient(auth_provider=provider, repository=REPO)
    with pytest.raises(ControllerAuthError) as captured:
        client.authority_key_for(REPO, required_permissions={"actions": "read"})
    error = captured.value
    assert (error.stage, error.category) == ("github_api", "rejected_or_malformed")
    assert error.__context__ is None
    assert error.__cause__ is None
    assert sentinel not in str(error)
    assert sends == ["/app"]
    assert provider._credentials == {}


@pytest.mark.parametrize(
    ("granted", "required"),
    [({"issues": "read"}, {"issues": "write"}), ({}, {"issues": "read"})],
)
def test_mint_rejects_insufficient_granted_permissions_without_publication(tmp_path: Path, granted, required) -> None:
    mint_count = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        mint_count[0] += 1
        return httpx.Response(
            200,
            json={
                "token": f"insufficient-{mint_count[0]}",
                "expires_at": "2027-01-15T08:02:00Z",
                "permissions": granted,
                "repository_selection": "selected",
                "repositories": [{"full_name": REPO}],
            },
        )

    provider = app_provider(tmp_path, handler)
    for expected_mint_count in (1, 2):
        with pytest.raises(ControllerAuthError) as captured:
            provider.credential_for(REPO, required)
        assert captured.value.stage == "token"
        assert captured.value.category == "invalid_or_insufficient"
        assert mint_count == [expected_mint_count]


@pytest.mark.parametrize("total_count", [2, None])
def test_incomplete_mint_rejects_unproven_fallback_total(tmp_path: Path, total_count) -> None:
    mint_count = [0]
    listing_count = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        if request.url.path.endswith("/access_tokens"):
            mint_count[0] += 1
            return httpx.Response(200, json={"token": f"minted-{mint_count[0]}", "expires_at": "2027-01-15T08:02:00Z", "permissions": {}})
        listing_count[0] += 1
        body = {"repositories": [{"full_name": REPO}]}
        if total_count is not None:
            body["total_count"] = total_count
        return httpx.Response(200, json=body)

    provider = app_provider(tmp_path, handler)
    for expected_count in (1, 2):
        with pytest.raises(ControllerAuthError) as captured:
            provider.credential_for(REPO, {})
        assert captured.value.stage == "repository_grant"
        assert captured.value.category == "broader_or_unproven"
        assert mint_count == [expected_count]
        assert listing_count == [expected_count]


def test_app_authentication_uses_shared_request_boundary(tmp_path: Path) -> None:
    admitted = []
    observed = []
    sends = []

    def handler(request: httpx.Request) -> httpx.Response:
        sends.append(request.url.path)
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        return httpx.Response(200, json={"token": "minted", "expires_at": "2027-01-15T08:02:00Z", "permissions": {}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]})

    configure_github_request_boundary(lambda context: (admitted.append(context), False)[1], observed.append)
    try:
        with pytest.raises(ControllerAuthError):
            app_provider(tmp_path, handler).credential_for(REPO, {})
        assert sends == []
        assert len(admitted) == len(observed) == 1
        admitted.clear()
        observed.clear()
        configure_github_request_boundary(lambda context: admitted.append(context) or True, observed.append)
        credential = app_provider(tmp_path, handler).credential_for(REPO, {})
    finally:
        configure_github_request_boundary()
    assert credential.token == "minted"
    assert [context.subsystem for context in admitted] == ["controller-auth"] * 3
    assert [context.endpoint_template for context in admitted] == ["/app", "/repos/owner/project/installation", "/app/installations/{id}/access_tokens"]
    assert [outcome.context.endpoint_template for outcome in observed] == [context.endpoint_template for context in admitted]


@pytest.mark.parametrize("failure_stage", ["identity", "grant"])
def test_diagnostic_traceback_does_not_expose_wire_credentials(tmp_path: Path, failure_stage: str) -> None:
    import io

    from loguru import logger

    observed_jwt = [""]
    minted_secret = "DISTINCTIVE-MINTED-TOKEN"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            observed_jwt[0] = request.headers["Authorization"].removeprefix("Bearer ")
            if failure_stage == "identity":
                return httpx.Response(503, json={"message": "unavailable"})
            return httpx.Response(200, json={"id": 123, "slug": "controller"})
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 456})
        return httpx.Response(200, json={"token": minted_secret, "expires_at": "2027-01-15T08:02:00Z", "permissions": {}, "repository_selection": "all"})

    output = io.StringIO()
    sink = logger.add(output, format="{message}", backtrace=True, diagnose=True)
    try:
        with pytest.raises(ControllerAuthError) as captured:
            app_provider(tmp_path, handler).credential_for(REPO, {})
        logger.opt(exception=captured.value).error("controller authentication unavailable")
    finally:
        logger.remove(sink)
    rendered = output.getvalue()
    assert observed_jwt[0]
    assert observed_jwt[0] not in rendered
    assert minted_secret not in rendered
    assert captured.value.stage in {"github_api", "repository_grant"}


@pytest.mark.parametrize("drain_at", ["discovery", "admission", "mint"])
def test_startup_mint_boundary(tmp_path, scoped_app, drain_at):
    from threading import Event

    from auto_coder.util.github_request_outcome import DeliveryCertainty, cancel_github_reads_when

    _, _, requests, scopes, reply = scoped_app
    draining = Event()
    admitted, observed = [], []

    def send(request):
        if request.method == "POST" and drain_at == "mint":
            draining.set()
        return reply(request)

    def admit(context):
        admitted.append(context)
        if context.method == "POST" and drain_at == "admission":
            draining.set()

    def observe(outcome):
        observed.append(outcome)
        if drain_at == "discovery" and outcome.status == 200 and outcome.context.endpoint_template.endswith("/installation"):
            draining.set()

    provider = app_provider(tmp_path, send)
    configure_github_request_boundary(admit, observe)
    try:
        with cancel_github_reads_when(lambda _: draining.is_set(), interrupt_in_flight=True):
            if drain_at == "mint":
                accepted = provider.credential_for(REPO, {})
                assert observed[-1].status == 201
                assert observed[-1].delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED
            else:
                with pytest.raises(ControllerAuthError, match="github_api"):
                    provider.credential_for(REPO, {})
                assert requests == [("GET", "/app"), ("GET", f"/repos/{REPO}/installation")]
                if drain_at == "admission":
                    assert observed[-1].delivery is DeliveryCertainty.DEFINITELY_NOT_SENT
        assert draining.is_set()
        assert len(admitted) == (2 if drain_at == "discovery" else 3)
        assert [a.attempt_id for a in admitted] == [o.context.attempt_id for o in observed]
        recovered = provider.credential_for(REPO, {})
        if drain_at == "mint":
            assert recovered is accepted
        assert scopes == [{}]
    finally:
        configure_github_request_boundary()
