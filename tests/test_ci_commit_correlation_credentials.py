"""Mocked production-client regressions for strict CI commit correlation."""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from auto_coder.automation_engine import AutomationEngine
from auto_coder.entity_invalidation import CIWebhookDelivery, DurableInvalidationQueue, EntityIdentity
from auto_coder.github_controller_auth import ControllerCredential, select_controller_auth
from auto_coder.github_request_governor import GitHubRequestDeferred, GitHubRequestGovernor
from auto_coder.util.gh_cache import GitHubClient, create_controller_client
from auto_coder.util.github_request_outcome import DeliveryCertainty, GitHubRequestError, configure_github_request_boundary

REPO = "owner/repo"
RESOURCE = f"https://api.github.com/repos/{REPO}/commits/abc/pulls"
NUMERIC_RESOURCE = "https://api.github.com/repositories/1300192/commits/abc/pulls"


@dataclass
class ReadProvider:
    selections: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    fail_at: int = 0

    def credential_for(self, repository, required_permissions):
        self.selections.append((repository, dict(required_permissions)))
        assert (repository, required_permissions) == (REPO, {"pull_requests": "read"})
        if len(self.selections) == self.fail_at:
            raise RuntimeError("installation acquisition unavailable")
        return ControllerCredential(f"installation-{len(self.selections)}", "app", repository=repository, permissions=(("pull_requests", "read"),))


@pytest.fixture
def wire(tmp_path, monkeypatch):
    now = [1800000000.0]
    governor = GitHubRequestGovernor(store_path=tmp_path / "governor.sqlite3", wall_time=lambda: now[0], monotonic=lambda: now[0])
    sent = []
    observed = []
    replies = []

    def send(_transport, request):
        sent.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, payload, headers = reply
        return httpx.Response(status, json=payload, headers=headers, request=request)

    def observe(outcome):
        observed.append(outcome)
        governor.observe(outcome)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    configure_github_request_boundary(governor.admit, observe)
    try:
        yield SimpleNamespace(now=now, sent=sent, observed=observed, replies=replies)
    finally:
        configure_github_request_boundary()
        governor.close()


@pytest.mark.parametrize("link_resource", [RESOURCE, NUMERIC_RESOURCE])
def test_composed_client_drain_uses_exact_read_credentials_on_every_page(tmp_path, wire, link_resource):
    provider = ReadProvider()
    client = create_controller_client(REPO, auth_provider=provider)
    assert client.token == ""
    wire.replies.extend([(200, [{"number": 11}], {"Link": f'<{link_resource}?per_page=100&page=2>; rel="next", <{link_resource}?per_page=100&page=2>; rel="last"'}), (200, [{"number": 12}, {"number": 11}], {})])
    queue = DurableInvalidationQueue(tmp_path / "events.sqlite3")
    queue.accept_ci_delivery(CIWebhookDelivery(REPO, "delivery", "check_run", "completed", (), "abc"), now=0)
    engine = SimpleNamespace(github=client, invalidations=queue)
    asyncio.run(AutomationEngine._drain_ci_webhooks(engine, REPO))
    identities = []
    while claim := queue.claim(REPO):
        identities.append(claim.identity)
    assert identities == [EntityIdentity(REPO, "pr", 11), EntityIdentity(REPO, "pr", 12)]
    assert provider.selections == [(REPO, {"pull_requests": "read"})] * 2
    assert [request.headers["Authorization"] for request in wire.sent] == ["Bearer installation-1", "Bearer installation-2"]
    assert [str(request.url) for request in wire.sent] == [f"{RESOURCE}?per_page=100", f"{RESOURCE}?per_page=100&page=2"]
    assert len(wire.observed) == 2
    assert all(result.delivery is DeliveryCertainty.HTTP_RESPONSE_RECEIVED and result.context.kind == "read" for result in wire.observed)
    assert queue.seconds_until_next_ci(REPO) is None


@pytest.mark.parametrize("link_resource", [RESOURCE, NUMERIC_RESOURCE])
@pytest.mark.parametrize("failure", ["acquisition", "cooldown", "schema", "http", "transport"])
def test_partial_drain_retains_correlation_across_restart(tmp_path, wire, monkeypatch, failure, link_resource):
    provider = ReadProvider(fail_at=2 if failure == "acquisition" else 0)
    client = create_controller_client(REPO, auth_provider=provider)
    headers = {"Link": f'<{link_resource}?page=2>; rel="next"'}
    if failure == "cooldown":
        headers.update({"X-RateLimit-Limit": "60", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(wire.now[0] + 600))})
    wire.replies.append((200, [{"number": 11}], headers))
    if failure == "schema":
        wire.replies.append((200, [{"number": 12}, {}], {}))
    elif failure == "http":
        wire.replies.append((503, {"message": "unavailable"}, {}))
    elif failure == "transport":
        wire.replies.append(httpx.ReadError("synthetic read failure"))
    path = tmp_path / "events.sqlite3"
    queue = DurableInvalidationQueue(path)
    queue.accept_ci_delivery(CIWebhookDelivery(REPO, "delivery", "check_run", "completed", (), "abc"), now=0)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wire.now[0])
    asyncio.run(AutomationEngine._drain_ci_webhooks(SimpleNamespace(github=client, invalidations=queue), REPO))
    assert queue.claim(REPO) is None
    assert len(wire.sent) == (1 if failure in {"acquisition", "cooldown"} else 2)
    if failure == "cooldown":
        with pytest.raises(GitHubRequestDeferred) as deferred:
            client.get_pull_request_numbers_for_commit(REPO, "abc")
        assert deferred.value.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT
        assert deferred.value.reason == "rate_limit_cooldown"
        assert deferred.value.retry_at == wire.now[0] + 600
        assert len(wire.sent) == 1
    wire.now[0] += 601
    reopened = DurableInvalidationQueue(path)
    reopened.recover(REPO)
    assert reopened.claim_ci_correlation(REPO) == "abc"
    wire.replies.append((200, [], {}))
    assert client.get_pull_request_numbers_for_commit(REPO, "abc") == []
    assert reopened.finish_ci_correlation(REPO, "abc", []) is True
    assert reopened.seconds_until_next_ci(REPO) is None
    assert reopened.claim(REPO) is None


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/repos/owner/repo/commits/abc/pulls?page=2",
        "http://api.github.com/repos/owner/repo/commits/abc/pulls?page=2",
        "https://api.github.com.evil.example/repos/owner/repo/commits/abc/pulls?page=2",
        "https://user@api.github.com/repos/owner/repo/commits/abc/pulls?page=2",
        "https://api.github.com:444/repos/owner/repo/commits/abc/pulls?page=2",
        "https://api.github.com/repos/other/repo/commits/abc/pulls?page=2",
        "https://api.github.com/repos/owner/repo/commits/def/pulls?page=2",
        "https://api.github.com/repos/owner/repo/issues?page=2",
        f"{RESOURCE}/?page=2",
        f"{RESOURCE}?page=2#fragment",
        f"{RESOURCE}?page=2&state=open",
        f"{RESOURCE}?page=2&page=3",
        f"{RESOURCE}?page=",
        f"{RESOURCE}?page=two",
        f"{RESOURCE}?page=2&bad",
        "/repos/owner/repo/commits/abc/pulls?page=2",
    ],
)
@pytest.mark.parametrize("relation", ["next", "last"])
def test_pagination_rejects_every_unscoped_link_before_credential_selection(wire, target, relation):
    provider = ReadProvider()
    client = create_controller_client(REPO, auth_provider=provider)
    wire.replies.append((200, [{"number": 11}], {"Link": f'<{target}>; rel="{relation}"'}))
    with pytest.raises((RuntimeError, ValueError)):
        client.get_pull_request_numbers_for_commit(REPO, "abc")
    assert len(wire.sent) == 1
    assert len(provider.selections) == 1


@pytest.mark.parametrize("link", ["garbage", "", f"<{RESOURCE}?page=2>", f'<{RESOURCE}?page=2>; rel="next", broken', f'<{RESOURCE}?page=2>; rel="next", <{RESOURCE}?page=3>; rel="next"'])
def test_malformed_links_do_not_silently_complete(wire, link):
    wire.replies.append((200, [], {"Link": link}))
    with pytest.raises(RuntimeError):
        GitHubClient("personal").get_pull_request_numbers_for_commit(REPO, "abc")
    assert len(wire.sent) == 1


@pytest.mark.parametrize("payload", [{}, [None], [{}], [{"number": True}], [{"number": 0}], [{"number": -1}], [{"number": "12"}]])
def test_malformed_pr_targets_are_unavailable(wire, payload):
    wire.replies.append((200, payload, {}))
    with pytest.raises(RuntimeError):
        GitHubClient().get_pull_request_numbers_for_commit(REPO, "abc")
    assert len(wire.sent) == 1


@pytest.mark.parametrize("token", ["", "personal"])
def test_non_provider_compatibility_and_complete_empty(wire, token):
    wire.replies.append((200, [], {}))
    assert GitHubClient(token).get_pull_request_numbers_for_commit(REPO, "abc") == []
    assert wire.sent[0].headers.get("Authorization") == (f"Bearer {token}" if token else None)


def test_provider_acquisition_failure_never_sends_anonymous_request(wire):
    provider = ReadProvider(fail_at=1)
    with pytest.raises(RuntimeError, match="acquisition unavailable"):
        create_controller_client(REPO, auth_provider=provider).get_pull_request_numbers_for_commit(REPO, "abc")
    assert wire.sent == []
    assert len(provider.selections) == 1


def test_repository_binding_mismatch_never_selects_or_sends(wire):
    provider = ReadProvider()
    with pytest.raises(RuntimeError, match="binding mismatch"):
        create_controller_client(REPO, auth_provider=provider).get_pull_request_numbers_for_commit("other/repo", "abc")
    assert wire.sent == []
    assert provider.selections == []


def test_real_app_provider_renews_exact_read_grant_between_pages(tmp_path, wire, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = tmp_path / "synthetic.pem"
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    config = tmp_path / "config.toml"
    config.write_text(f'[github-app-auto-coder-controller]\napp_id = 17\nprivate_key_path = "{key_path}"\n', encoding="utf-8")
    minted = []
    business = []

    def send(_transport, request):
        import json

        if request.url.path == "/app":
            payload = {"id": 17, "slug": "controller"}
        elif request.url.path == f"/repos/{REPO}/installation":
            payload = {"id": 27}
        elif request.url.path == "/app/installations/27/access_tokens":
            assert json.loads(request.content) == {"repositories": ["repo"], "permissions": {"pull_requests": "read"}}
            minted.append(f"app-installation-{len(minted) + 1}")
            payload = {"token": minted[-1], "expires_at": datetime.fromtimestamp(wire.now[0] + 120, timezone.utc).isoformat(), "permissions": {"pull_requests": "read"}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]}
        else:
            assert str(request.url).split("?", 1)[0] == RESOURCE
            business.append(request)
            if len(business) == 1:
                wire.now[0] += 121
                return httpx.Response(200, json=[{"number": 11}], headers={"Link": f'<{RESOURCE}?page=2>; rel="next"'}, request=request)
            payload = [{"number": 12}]
        return httpx.Response(200, json=payload, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    provider = select_controller_auth(REPO, config_path=config, home=tmp_path, clock=lambda: wire.now[0])
    client = create_controller_client(REPO, auth_provider=provider)
    assert client.token == ""
    assert client.get_pull_request_numbers_for_commit(REPO, "abc") == [11, 12]
    assert minted == ["app-installation-1", "app-installation-2"]
    assert [request.headers["Authorization"] for request in business] == [f"Bearer {token}" for token in minted]
    assert len(wire.observed) == 8


@pytest.mark.parametrize("link_resource", [RESOURCE, NUMERIC_RESOURCE])
def test_pagination_cycle_is_unavailable_without_extra_send(wire, link_resource):
    wire.replies.append((200, [{"number": 11}], {"Link": f'<{link_resource}?per_page=100>; rel="next"'}))
    provider = ReadProvider()
    with pytest.raises(RuntimeError, match="did not terminate safely"):
        create_controller_client(REPO, auth_provider=provider).get_pull_request_numbers_for_commit(REPO, "abc")
    assert len(wire.sent) == len(provider.selections) == 1


def test_transport_uncertainty_is_not_replayed(wire):
    wire.replies.append(httpx.ReadError("synthetic read failure"))
    with pytest.raises(GitHubRequestError) as failure:
        create_controller_client(REPO, auth_provider=ReadProvider()).get_pull_request_numbers_for_commit(REPO, "abc")
    assert failure.value.outcome.delivery is DeliveryCertainty.INDETERMINATE
    assert len(wire.sent) == 1


@pytest.mark.parametrize(
    "target",
    [
        NUMERIC_RESOURCE.replace("api.github.com", "evil.example"),
        NUMERIC_RESOURCE.replace("https:", "http:"),
        NUMERIC_RESOURCE.replace("api.github.com", "user@api.github.com"),
        NUMERIC_RESOURCE.replace("api.github.com", "api.github.com:444"),
        NUMERIC_RESOURCE.replace("/1300192/", "/0/"),
        NUMERIC_RESOURCE.replace("/1300192/", "/owner/repo/"),
        NUMERIC_RESOURCE.replace("/abc/", "/def/"),
        NUMERIC_RESOURCE.replace("/pulls", "/issues"),
        NUMERIC_RESOURCE + "/",
        NUMERIC_RESOURCE + "?page=2&page=3",
        NUMERIC_RESOURCE + "?page=2&per_page=0",
        NUMERIC_RESOURCE + "?page=2&state=open",
        NUMERIC_RESOURCE + "?page=2#fragment",
    ],
)
@pytest.mark.parametrize("relation", ["next", "last"])
def test_numeric_alias_rejects_unsafe_controls_before_credentials(wire, target, relation):
    provider = ReadProvider()
    target = target if "?" in target else target + "?page=2"
    wire.replies.append((200, [{"number": 11}], {"Link": f'<{target}>; rel="{relation}"'}))
    with pytest.raises((RuntimeError, ValueError)):
        create_controller_client(REPO, auth_provider=provider).get_pull_request_numbers_for_commit(REPO, "abc")
    assert len(wire.sent) == len(provider.selections) == 1


def test_numeric_alias_redirect_is_not_followed(wire):
    provider = ReadProvider()
    wire.replies.extend(
        [
            (200, [{"number": 11}], {"Link": f'<{NUMERIC_RESOURCE}?page=2>; rel="next"'}),
            (302, [], {"Location": NUMERIC_RESOURCE + "?page=2"}),
        ]
    )
    with pytest.raises(httpx.HTTPStatusError):
        create_controller_client(REPO, auth_provider=provider).get_pull_request_numbers_for_commit(REPO, "abc")
    assert [str(request.url) for request in wire.sent] == [RESOURCE + "?per_page=100", RESOURCE + "?page=2"]
    assert len(provider.selections) == 2
