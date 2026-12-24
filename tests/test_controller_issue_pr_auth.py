from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.execution_trace import get_trace_collector
from auto_coder.github_controller_auth import ControllerCredential, ControllerIdentity
from auto_coder.issue_processor import _create_pr_for_issue
from auto_coder.pr_processor import (
    _is_dependabot_pr,
    _is_empty_pr,
    _is_feature_slotless_dependabot_pr,
    _is_local_llm_pr,
    _start_mergeability_remediation,
    evaluate_dependency_bot_admission,
)
from auto_coder.pr_repair_dispatch import PRRepairResult, RepairDisposition
from auto_coder.util.gh_cache import GitHubClient, create_controller_client
from tests.ci_observation_fakes import authoritative_ci_status
from tests.pr_automation_fakes import install_pr_history


def test_strict_pr_readers_use_current_installation_at_each_send():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    payload = {"number": 7, "state": "open", "body": "", "head": {"sha": "abc", "ref": "branch", "repo": {"full_name": "owner/repo"}}, "base": {"ref": "main"}}
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")
    with patch("auto_coder.util.gh_cache._strict_request", side_effect=lambda *a, **kw: httpx.Response(200, json=payload, request=request)) as send:
        assert client.get_pull_request_metadata_strict("owner/repo", 7) == payload
        assert client.get_pull_request_head_sha_strict("owner/repo", 7) == "abc"
        assert client.get_pull_request_repair_metadata_strict("owner/repo", 7).head_sha == "abc"
        assert client.get_pull_request_routing_metadata_strict("owner/repo", 7).head_sha == "abc"
    assert [call.kwargs["headers"]["Authorization"] for call in send.call_args_list] == ["Bearer installation-one", "Bearer installation-two", "Bearer installation-two", "Bearer installation-two"]
    assert provider.requests == [("owner/repo", {"pull_requests": "read"})] * 4


def test_provider_link_projection_uses_installation_for_read_and_update():
    from auto_coder.codex_pr_attribution import AttributionDisposition
    from auto_coder.pr_processor import _link_codex_cloud_pr_to_issue

    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    origin = SimpleNamespace(repository="owner/repo", pr_number=7, provider="codex-cloud", task_id="task-123")
    attribution = SimpleNamespace(disposition=AttributionDisposition.VERIFIED, origin=origin)
    bindings = Mock()
    bindings.get.return_value = attribution
    transport = Mock()
    request = httpx.Request("PATCH", "https://api.github.com/repos/owner/repo/pulls/7")
    transport.request.return_value = httpx.Response(200, json={"number": 7}, request=request)
    read_request = httpx.Request("GET", str(request.url))
    with (
        patch("auto_coder.util.gh_cache._strict_request", return_value=httpx.Response(200, json={"number": 7, "body": "body"}, request=read_request)) as read,
        patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport),
        patch("auto_coder.pr_processor.CodexPrAttributionRepository", return_value=bindings),
        patch("auto_coder.pr_processor.resolve_codex_pr_origin", return_value=attribution),
        patch("auto_coder.pr_processor.canonical_codex_cloud_task_url", return_value="https://example.test/task-123"),
        patch("auto_coder.pr_processor.validate_issue_references"),
    ):
        result = _link_codex_cloud_pr_to_issue("owner/repo", {"number": 7}, client)
    assert result.status == "updated"
    assert read.call_args.kwargs["headers"]["Authorization"] == "Bearer installation-one"
    assert transport.request.call_args.kwargs["headers"]["Authorization"] == "Bearer installation-two"
    assert provider.requests == [("owner/repo", {"pull_requests": "read"}), ("owner/repo", {"pull_requests": "write"})]


class RenewableProvider:
    def __init__(self) -> None:
        self.tokens = ["installation-one", "installation-two"]
        self.calls = 0
        self.requests = []

    def credential_for(self, repo_name, required_permissions):
        self.requests.append((repo_name, dict(required_permissions)))
        token = self.tokens[min(self.calls, 1)]
        self.calls += 1
        return ControllerCredential(
            token,
            "app",
            repository=repo_name,
            permissions=tuple(sorted(required_permissions.items())),
            expires_at=datetime.now(timezone.utc),
            app_id=7,
            installation_id=11,
            snapshot_id=str(self.calls),
        )

    def identity_for(self, repo_name):
        return ControllerIdentity("auto-coder[bot]", app_id=7)

    def invalidate(self, credential):
        return None


def test_ci_authority_namespace_is_stable_across_token_renewal():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")

    first = client.authority_key_for("owner/repo", required_permissions={"actions": "read", "checks": "read"})
    second = client.authority_key_for("owner/repo", required_permissions={"checks": "read", "actions": "read"})

    assert first == second
    assert "installation-one" not in first
    assert "installation-two" not in second


def test_uncertain_deployment_approval_is_not_repeated_after_renewal():
    from auto_coder.util.github_action import GitHubActionsStatusResult, check_github_actions_and_exit_if_in_progress

    class ApprovalProvider(RenewableProvider):
        def credential_for(self, repo_name, required_permissions):
            self.calls = 1 if renewed[0] else 0
            return super().credential_for(repo_name, required_permissions)

    renewed = [False]
    from tests.pr_automation_fakes import install_pr_history

    provider = ApprovalProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    install_pr_history(client, "head")
    requests = []

    def send(method, url, **kwargs):
        method = method.upper()
        requests.append((method, url, kwargs["headers"]["Authorization"]))
        request = httpx.Request(method, url)
        if method == "POST":
            renewed[0] = True
            raise httpx.ReadError("approval response lost", request=request)
        if url.endswith("/pending_deployments"):
            return httpx.Response(200, json=[{"environment": {"id": 3}}], request=request)
        return httpx.Response(200, json={"id": 987654, "run_attempt": 2, "head_sha": "head", "status": "waiting"}, request=request)

    transport = Mock()
    transport.request.side_effect = send
    checks = GitHubActionsStatusResult(in_progress=True, waiting_runs=[(987654, 2, "head")])
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        for _ in range(2):
            assert not check_github_actions_and_exit_if_in_progress(
                "owner/repo",
                {"number": 7},
                AutomationConfig(),
                github_client=client,
                switch_branch_on_in_progress=False,
                github_checks=checks,
            )

    assert len([request for request in requests if request[0] == "POST"]) == 1
    assert {request[2] for request in requests} == {"Bearer installation-one", "Bearer installation-two"}


def test_ci_authority_namespace_separates_personal_credentials():
    first = GitHubClient(token="personal-one")
    second = GitHubClient(token="personal-two")
    permissions = {"actions": "read", "checks": "read"}
    assert first.authority_key_for("owner/repo", required_permissions=permissions) != second.authority_key_for("owner/repo", required_permissions=permissions)


def test_linked_pr_reconciliation_uses_installation_for_both_reads(monkeypatch):
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    sent = []

    def wire(_transport, request):
        sent.append(request)
        if request.url.path == "/graphql":
            return httpx.Response(200, json={"data": {"repository": {"issue": {"closedByPullRequestsReferences": {"nodes": [{"number": 7, "repository": {"owner": {"login": "owner"}, "name": "repo"}}], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}, request=request)
        return httpx.Response(200, json={"number": 7, "state": "open"}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
    assert client.has_linked_pr("owner/repo", 42) is True
    assert [request.headers["Authorization"] for request in sent] == ["bearer installation-one", "Bearer installation-two"]
    assert provider.requests == [("owner/repo", {"issues": "read", "pull_requests": "read"}), ("owner/repo", {"pull_requests": "read"})]


def test_issue_list_and_pr_commits_use_installation_credentials():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues")
    transport.request.side_effect = [httpx.Response(200, json=[], request=request), httpx.Response(200, json=[], request=request)]
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        assert client.get_open_issues("owner/repo") == []
        assert client.get_pr_commits("owner/repo", 7) == []
    assert [call.kwargs["headers"]["Authorization"] for call in transport.request.call_args_list] == ["Bearer installation-one", "Bearer installation-two"]
    assert provider.requests == [("owner/repo", {"issues": "read"}), ("owner/repo", {"pull_requests": "read"})]


def test_live_open_entities_and_pr_lookup_use_installation_credentials():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues")
    response = httpx.Response(200, json=[], request=request)
    transport = Mock()
    transport.request.return_value = httpx.Response(200, json={"number": 7}, request=request)
    sent = []

    def strict_send(*args, **kwargs):
        sent.append(kwargs["headers"]["Authorization"])
        return response

    with patch("auto_coder.util.gh_cache._strict_request", side_effect=strict_send), patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        entities = client.get_open_entities_strict("owner/repo")
        assert entities.issues == [] and entities.pull_requests == []
        assert client.get_pull_request("owner/repo", 7)["number"] == 7
    assert sent == ["Bearer installation-one", "Bearer installation-two"]
    assert transport.request.call_args.kwargs["headers"]["Authorization"] == "Bearer installation-two"
    assert provider.requests == [("owner/repo", {"issues": "read"}), ("owner/repo", {"pull_requests": "read"}), ("owner/repo", {"pull_requests": "read"})]


def test_candidate_and_review_reads_use_renewed_installation_credentials():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls")
    transport.request.side_effect = [
        httpx.Response(200, json=[{"number": 7}], request=request),
        httpx.Response(200, json={"number": 7, "head": {"ref": "issue-7"}, "base": {}, "user": {"login": "auto-coder[bot]", "id": 101}}, request=request),
        httpx.Response(200, json=[], request=request),
    ]
    sent = []
    responses = iter(transport.request.side_effect)
    transport.request.side_effect = lambda *args, **kwargs: (sent.append(kwargs["headers"]["Authorization"]), next(responses))[1]
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        candidate = client.get_open_prs_json("owner/repo")[0]
        assert candidate["number"] == 7
        assert _is_dependabot_pr(candidate, ControllerIdentity("auto-coder[bot]", account_id=101, app_id=7)) is False
        assert client.get_pr_reviews_strict("owner/repo", 7) == []
    assert sent == ["Bearer installation-one", "Bearer installation-two", "Bearer installation-two"]
    assert provider.requests == [("owner/repo", {"pull_requests": "read"})] * 3


def test_sub_issue_link_reads_and_writes_use_installation_credentials():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues/42/sub_issues")
    transport.request.side_effect = [httpx.Response(200, json=[], request=request), httpx.Response(201, json={}, request=request)]
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        assert client.add_sub_issue("owner/repo", 42, 43, sub_issue_id=101) is True
    assert [call.kwargs["headers"]["Authorization"] for call in transport.request.call_args_list] == ["bearer installation-one", "bearer installation-two"]
    assert provider.requests == [("owner/repo", {"issues": "read"}), ("owner/repo", {"issues": "write"})]


def test_issue_declaration_discovery_uses_installation_credentials():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues")
    transport.request.side_effect = [httpx.Response(200, json=[{"number": 42}], request=request), httpx.Response(200, json=[], request=request)]
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        assert client.get_open_issue_declarations("owner/repo", limit=1) == [{"number": 42}]
    assert [call.kwargs["headers"]["Authorization"] for call in transport.request.call_args_list] == ["Bearer installation-one", "Bearer installation-two"]
    assert provider.requests == [("owner/repo", {"issues": "read"})] * 2


def test_open_pr_membership_observation_renews_on_each_page():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls")
    responses = iter([httpx.Response(200, json=[{"number": 7}], headers={"Link": '<https://api.github.com/repos/owner/repo/pulls?page=2>; rel="next"'}, request=request), httpx.Response(200, json=[{"number": 8}], request=request)])
    sent = []
    transport.request.side_effect = lambda *args, **kwargs: (sent.append(kwargs["headers"]["Authorization"]), next(responses))[1]
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        assert client.get_open_pull_requests("owner/repo") == [{"number": 7}, {"number": 8}]
    assert sent == ["Bearer installation-one", "Bearer installation-two"]


def test_held_api_resolves_renewed_installation_credential_for_each_send():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    transport.request.side_effect = [
        httpx.Response(200, json={"number": 1}, request=httpx.Request("GET", "https://api.github.com/one")),
        httpx.Response(200, json={"number": 2}, request=httpx.Request("GET", "https://api.github.com/two")),
    ]

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        api = client.api_for("owner/repo", required_permissions={"pull_requests": "read"})
        assert api("/repos/owner/repo/pulls/1", verb="GET")["number"] == 1
        assert api("/repos/owner/repo/pulls/2", verb="GET")["number"] == 2

    assert transport.request.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer installation-one"
    assert transport.request.call_args_list[1].kwargs["headers"]["Authorization"] == "Bearer installation-two"
    assert provider.calls == 2


def test_conflict_remediation_metadata_read_uses_injected_installation_credential():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/128")
    transport.request.return_value = httpx.Response(
        200,
        json={
            "number": 128,
            "user": {"login": "auto-coder[bot]"},
            "body": "",
            "head": {
                "ref": "issue-128",
                "sha": "d" * 40,
                "repo": {"full_name": "owner/repo"},
            },
            "base": {
                "ref": "main",
                "sha": "e" * 40,
                "repo": {"full_name": "owner/repo"},
            },
        },
        request=request,
    )
    admitted = PRRepairResult(RepairDisposition.ACCEPTED_OR_UNCERTAIN, reason="queued")

    with (
        patch(
            "auto_coder.pr_processor.check_pr_repair_exhaustion",
            return_value=None,
        ),
        patch(
            "auto_coder.pr_processor._offer_selected_local_pr_repair",
            return_value=admitted,
        ),
        patch(
            "auto_coder.util.gh_cache.get_caching_client",
            return_value=transport,
        ),
    ):
        actions = _start_mergeability_remediation(128, "DIRTY", "owner/repo", client)

    sent = transport.request.call_args
    assert sent.kwargs["method"].upper() == "GET"
    assert sent.kwargs["url"] == str(request.url)
    assert sent.kwargs["headers"]["Authorization"] == "Bearer installation-one"
    assert provider.requests == [("owner/repo", {"pull_requests": "read"})]
    assert actions.repair_result is admitted


def test_conflict_remediation_app_credential_failure_never_sends_personal_fallback():
    provider = Mock()
    provider.credential_for.side_effect = RuntimeError("installation unavailable")
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()

    with (
        patch(
            "auto_coder.pr_processor.check_pr_repair_exhaustion",
            return_value=None,
        ),
        patch(
            "auto_coder.util.gh_cache.get_caching_client",
            return_value=transport,
        ),
    ):
        actions = _start_mergeability_remediation(128, "DIRTY", "owner/repo", client)

    transport.request.assert_not_called()
    assert any("installation unavailable" in action for action in actions)


def test_controller_bot_local_origin_is_not_dependency_bot():
    pr = {
        "user": {"login": "auto-coder[bot]"},
        "body": "<!-- auto-coder:local-llm -->\n\nCloses #2876",
        "head": {"ref": "issue-2876-attempt-0-codex-cloud"},
    }
    identity = ControllerIdentity("auto-coder[bot]")
    assert _is_dependabot_pr(pr, identity) is False
    assert _is_local_llm_pr(pr, identity) is True


def test_unrelated_bot_behavior_is_unchanged():
    assert _is_dependabot_pr({"user": {"login": "renovate[bot]"}, "body": "Bump requests"}) is True
    assert _is_dependabot_pr({"user": {"login": "other[bot]"}, "body": "Generated update"}) is True


def test_issue_comments_use_controller_credentials_at_each_page():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues/1/comments")
    transport.request.side_effect = [
        httpx.Response(200, json=[{"id": number} for number in range(100)], request=request),
        httpx.Response(200, json=[{"id": 100}], request=request),
    ]

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        comments = client.get_issue_comments("owner/repo", 1)

    assert len(comments) == 101
    assert [call.kwargs["headers"]["Authorization"] for call in transport.request.call_args_list] == [
        "Bearer installation-one",
        "Bearer installation-two",
    ]


def test_management_issue_and_changed_file_reads_use_installation_credentials():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    transport.request.side_effect = [
        httpx.Response(200, json={"number": 42}, request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues/42")),
        httpx.Response(200, json={"number": 43}, request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues/43")),
        httpx.Response(200, json={"changed_files": 1}, request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")),
        httpx.Response(200, json=[{"filename": "src/app.py"}], request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7/files")),
    ]

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        assert client.get_issue("owner/repo", 42)["number"] == 42
        assert client.get_issue_strict("owner/repo", 43)["number"] == 43
        assert client.get_pr_changed_file_count("owner/repo", 7) == 1
        assert client.get_pr_changed_files("owner/repo", 7) == [{"filename": "src/app.py"}]

    assert [call.kwargs["headers"]["Authorization"] for call in transport.request.call_args_list] == [
        "Bearer installation-one",
        "Bearer installation-two",
        "Bearer installation-two",
        "Bearer installation-two",
    ]
    assert provider.requests == [
        ("owner/repo", {"issues": "read"}),
        ("owner/repo", {"issues": "read"}),
        ("owner/repo", {"pull_requests": "read"}),
        ("owner/repo", {"pull_requests": "read"}),
    ]


def test_strict_management_readers_refresh_installation_credentials_per_request():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    first_page = [{"id": number + 1, "body": f"comment {number + 1}", "user": {"id": 101, "login": "writer"}} for number in range(100)]
    responses = [
        httpx.Response(
            200,
            json=first_page,
            headers={"Link": '<https://api.github.com/repos/owner/repo/issues/7/comments?per_page=100&page=2>; rel="next"'},
            request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues/7/comments"),
        ),
        httpx.Response(200, json=[], request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues/7/comments")),
        httpx.Response(200, text="diff --git a/a b/a", request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")),
        httpx.Response(200, json={"changed_files": 1}, request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")),
        httpx.Response(200, json=[{"filename": "a"}], request=httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7/files")),
    ]

    with patch("auto_coder.util.gh_cache._strict_request", side_effect=responses) as strict_request:
        assert len(client.get_pr_comments_strict("owner/repo", 7)) == 100
        assert client.get_pr_diff_strict("owner/repo", 7).startswith("diff --git")
        assert client.get_pr_changed_file_count_strict("owner/repo", 7) == 1
        assert client.get_pr_changed_files_strict("owner/repo", 7) == [{"filename": "a"}]

    assert [call.kwargs["headers"]["Authorization"] for call in strict_request.call_args_list] == [
        "Bearer installation-one",
        "Bearer installation-two",
        "bearer installation-two",
        "Bearer installation-two",
        "Bearer installation-two",
    ]
    assert provider.requests == [("owner/repo", {"issues": "read"})] * 2 + [("owner/repo", {"pull_requests": "read"})] * 3


def test_pr_diff_uses_repository_installation_credential():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")
    transport.request.return_value = httpx.Response(200, text="diff --git a/a b/a", request=request)

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        assert client.get_pr_diff("owner/repo", 7) == "diff --git a/a b/a"

    sent = transport.request.call_args
    assert sent.kwargs["headers"]["Authorization"] == "bearer installation-one"
    assert sent.kwargs["headers"]["Accept"] == "application/vnd.github.v3.diff"
    assert provider.requests == [("owner/repo", {"pull_requests": "read"})]


def test_empty_pr_fallback_uses_app_diff_and_unavailable_diff_is_not_empty():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")
    transport.request.side_effect = [
        httpx.Response(200, text="diff --git a/a b/a\n+content", request=request),
        RuntimeError("installation read unavailable"),
    ]
    pr_data = {"number": 7}

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        assert _is_empty_pr(pr_data, repo_name="owner/repo", github_client=client) is False
        assert _is_empty_pr(pr_data, repo_name="owner/repo", github_client=client) is False

    assert [call.kwargs["headers"]["Authorization"] for call in transport.request.call_args_list] == [
        "bearer installation-one",
        "bearer installation-two",
    ]
    assert provider.requests == [("owner/repo", {"pull_requests": "read"})] * 2


def test_review_thread_mutations_use_repository_installation_credentials():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()

    def respond(*args, **kwargs):
        method = kwargs["method"] if "method" in kwargs else args[0]
        url = kwargs["url"] if "url" in kwargs else args[1]
        request = httpx.Request(method, url)
        if url.endswith("/graphql"):
            operation = "unresolveReviewThread" if "unresolveReviewThread" in kwargs["json"]["query"] else "resolveReviewThread"
            body = {"data": {operation: {"thread": {"id": "thread-1", "isResolved": operation == "resolveReviewThread"}}}}
        else:
            body = {"id": 22, "body": kwargs["json"]["body"]}
        return httpx.Response(200, json=body, request=request)

    transport.request.side_effect = respond
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        client.reply_to_review_thread("owner/repo", 7, 11, "reply")
        client.update_review_thread_comment("owner/repo", 22, "updated")
        client.resolve_review_thread("thread-1")
        client.unresolve_review_thread("thread-1")

    assert [call.kwargs["headers"]["Authorization"] for call in transport.request.call_args_list] == [
        "Bearer installation-one",
        "Bearer installation-two",
        "bearer installation-two",
        "bearer installation-two",
    ]
    assert provider.requests == [
        ("owner/repo", {"pull_requests": "write"}),
        ("owner/repo", {"pull_requests": "write"}),
        ("owner/repo", {"pull_requests": "write", "contents": "write"}),
        ("owner/repo", {"pull_requests": "write"}),
    ]


def test_issue_pr_publication_retains_server_author_observation():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("POST", "https://api.github.com/repos/owner/repo/pulls")
    transport.request.return_value = httpx.Response(
        201,
        json={
            "number": 73,
            "html_url": "https://github.com/owner/repo/pull/73",
            "user": {"login": "server-observed[bot]", "id": 909},
        },
        request=request,
    )
    config = AutomationConfig()
    config.PR_LABEL_COPYING_ENABLED = False

    with (
        patch("auto_coder.issue_processor.validate_issue_references"),
        patch("auto_coder.issue_processor.get_commit_log", return_value="commit"),
        patch(
            "auto_coder.issue_processor.run_llm_noedit_prompt",
            return_value='{"title":"Controller PR","body":"Publication body"}',
        ),
        patch(
            "auto_coder.issue_processor.parse_llm_output_as_json",
            return_value={"title": "Controller PR", "body": "Publication body"},
        ),
        patch("time.sleep"),
        patch.object(client, "find_pr_by_head_branch_strict", return_value=None) as strict_lookup,
        patch.object(client, "get_pr_closing_issues", return_value=[42]),
        patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport),
        get_trace_collector().start_execution("owner/repo", "issue", 42, origin="worker"),
    ):
        from tests.issue_execution_support import invoke_adopted

        result = invoke_adopted(
            _create_pr_for_issue,
            "owner/repo",
            {"number": 42, "title": "Route controller auth", "body": "Body", "labels": []},
            "issue-42",
            "main",
            "Implemented",
            client,
            config,
        )

    assert result.startswith("Successfully created PR")
    strict_lookup.assert_called_once_with("owner/repo", "issue-42")
    sent = transport.request.call_args
    assert sent.kwargs["headers"]["Authorization"] == "Bearer installation-one"
    payload = sent.kwargs["json"]
    assert (payload["title"], payload["head"], payload["base"]) == ("Controller PR", "issue-42", "main")
    assert "Closes #42" in payload["body"] and "Publication body" in payload["body"]
    assert "/changes/42.md" in payload["body"] and "/pull/10042" in payload["body"]
    snapshot = get_trace_collector().get_snapshot(item_type="issue", item_number=42)
    publication = [event for event in snapshot.events if event.stage_id == "issue.pr-publication"]
    assert len(publication) == 1
    assert publication[0].facts == {
        "issue_number": 42,
        "pr_number": 73,
        "pr_url": "https://github.com/owner/repo/pull/73",
        "pr_author": {"login": "server-observed[bot]", "id": 909},
    }


def test_controller_pr_creation_refuses_same_reviewer_app_before_send(
    tmp_path,
    monkeypatch,
):
    config_dir = tmp_path / ".auto-coder"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        "[github-app-auto-coder-controller]\n" "app_id = 7\n" 'private_key_path = "~/.auto-coder/controller.pem"\n' "[github-app-auto-coder-reviewer]\n" 'app_id = "7"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    client = create_controller_client("owner/repo")
    config = AutomationConfig()
    config.PR_LABEL_COPYING_ENABLED = False

    with (
        patch("auto_coder.issue_processor.validate_issue_references"),
        patch("auto_coder.issue_processor.get_commit_log", return_value="commit"),
        patch(
            "auto_coder.issue_processor.run_llm_noedit_prompt",
            return_value='{"title":"Controller PR","body":"Publication body"}',
        ),
        patch(
            "auto_coder.issue_processor.parse_llm_output_as_json",
            return_value={"title": "Controller PR", "body": "Publication body"},
        ),
        patch.object(client, "find_pr_by_head_branch_strict", return_value=None) as strict_lookup,
        patch.object(client, "api_for") as api_for,
    ):
        from tests.issue_execution_support import invoke_adopted

        result = invoke_adopted(
            _create_pr_for_issue,
            "owner/repo",
            {"number": 42, "title": "Route controller auth", "body": "Body"},
            "issue-42",
            "main",
            "Implemented",
            client,
            config,
        )

    assert result == "Failed to create PR for issue #42: Controller authentication failed (role_composition/same_app_id)"
    strict_lookup.assert_called_once_with("owner/repo", "issue-42")
    api_for.assert_not_called()


def test_issue_authority_read_renews_repository_credential_on_each_page():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/issues/1/sub_issues")
    transport.request.side_effect = [
        httpx.Response(200, json=[{"number": n} for n in range(2, 102)], request=request),
        httpx.Response(200, json=[{"number": 102}], request=request),
    ]
    sent = []

    def capture(*args, **kwargs):
        sent.append(kwargs["headers"]["Authorization"])
        return transport.request(*args, **kwargs)

    with patch("auto_coder.util.gh_cache.get_caching_client") as factory:
        factory.return_value.request.side_effect = capture
        result = client.get_direct_sub_issues_strict("owner/repo", 1)

    assert len(result) == 101
    assert sent == ["Bearer installation-one", "Bearer installation-two"]


def test_same_local_marker_only_exempts_proven_controller_actor():
    identity = ControllerIdentity("auto-coder[bot]", account_id=101, app_id=7)
    body = "<!-- auto-coder:local-llm -->\n\nCloses #2876"
    controller = {"user": {"login": "auto-coder[bot]", "id": 101}, "body": body}
    unrelated = {"user": {"login": "other[bot]", "id": 202}, "body": body}

    assert _is_dependabot_pr(controller, identity) is False
    assert _is_local_llm_pr(controller, identity) is True
    assert _is_dependabot_pr(unrelated, identity) is True
    assert _is_local_llm_pr(unrelated, identity) is False


def test_strict_head_lookup_preserves_no_cache_header_on_repository_adapter():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    api = Mock()
    api.pulls.list.return_value = []

    with patch.object(client, "api_for", return_value=api) as api_for:
        assert client.find_pr_by_head_branch_strict("owner/repo", "issue-2876") is None

    api_for.assert_called_once_with(
        "owner/repo",
        required_permissions={"pull_requests": "read"},
        extra_headers={"Cache-Control": "no-cache"},
    )


def test_linked_issue_cleanup_uses_injected_scoped_read_and_write_apis(tmp_path):
    from auto_coder.pr_processor import _close_linked_issues

    client = Mock()
    read_api = Mock()
    write_api = Mock()
    read_api.pulls.get.return_value = {"body": "Closes #42", "merge_commit_sha": "e" * 40, "merged": True}
    write_api.issues.create_comment.return_value = {"id": 1003}
    client.api_for.side_effect = [read_api, write_api]

    from auto_coder.linked_issue_closure import LinkedIssueClosureStore

    with patch("auto_coder.linked_issue_closure.LinkedIssueClosureStore", return_value=LinkedIssueClosureStore(tmp_path / "closure.db")):
        _close_linked_issues("owner/repo", 9, client, confirmed_merge_commit_sha="e" * 40)

    assert client.api_for.call_args_list == [
        __import__("unittest.mock").mock.call("owner/repo", required_permissions={"pull_requests": "read"}, extra_headers={"Cache-Control": "no-cache"}),
        __import__("unittest.mock").mock.call("owner/repo", required_permissions={"issues": "write"}),
    ]
    read_api.pulls.get.assert_called_once_with("owner", "repo", 9)
    write_api.issues.create_comment.assert_called_once_with("owner", "repo", 42, body="Closed by PR #9")
    write_api.issues.update.assert_called_once_with("owner", "repo", 42, state="closed")


def test_common_admission_distinguishes_same_body_controller_and_unrelated_bot():
    client = Mock()
    identity = ControllerIdentity("auto-coder[bot]", account_id=101, app_id=7)
    client.get_authenticated_controller_identity.return_value = identity
    config = AutomationConfig()
    config.IGNORE_DEPENDABOT_PRS = True
    body = "<!-- auto-coder:local-llm -->\n\nCloses #2876"

    controller = {"number": 1, "user": {"login": "auto-coder[bot]", "id": 101}, "body": body}
    unrelated = {"number": 2, "user": {"login": "other[bot]", "id": 202}, "body": body}

    assert evaluate_dependency_bot_admission(client, "owner/repo", controller, config).allowed is True
    assert evaluate_dependency_bot_admission(client, "owner/repo", unrelated, config).allowed is False


@pytest.mark.parametrize(
    ("login", "account_id", "body", "ordinary", "slotless"),
    [
        ("human", 42, "", True, False),
        ("human", 42, "<!-- auto-coder:local-llm -->", True, False),
        ("autocoder-controller[bot]", 361397398, "<!-- auto-coder:local-llm -->", True, False),
        ("autocoder-controller[bot]", 361397398, "<!-- auto-coder-publication-attempt:v1:claimed -->", False, False),
        ("unrelated[bot]", 43, "<!-- auto-coder:local-llm -->", False, False),
        ("dependabot[bot]", 49699333, "", False, True),  # Outliner #6278
        ("renovate[bot]", 29139614, "", False, False),  # renovatebot/renovate #49221
    ],
)
def test_failed_ci_admission_without_verified_cloud_publication(login, account_id, body, ordinary, slotless):
    client = Mock()
    client.get_authenticated_controller_identity.return_value = ControllerIdentity("autocoder-controller[bot]", 361397398)
    config = AutomationConfig()
    config.AUTO_MERGE_DEPENDABOT_PRS = True
    pr = {"number": 7, "state": "open", "mergeable": True, "body": body, "user": {"login": login, "id": account_id}, "head": {"ref": "feature", "sha": "a" * 40}}
    with patch("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=False, ids=[7])) as checks:
        decision = evaluate_dependency_bot_admission(client, "owner/repo", pr, config)

    assert _is_feature_slotless_dependabot_pr(pr) is slotless
    assert decision.allowed is ordinary
    if ordinary:
        checks.assert_not_called()
    else:
        checks.assert_called_once()
        assert decision.reason == "dependency-bot PR CI is not passing"


def test_issue_comment_uses_repository_scoped_controller_write_credential():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("POST", "https://api.github.com/repos/owner/repo/issues/42/comments")
    transport.request.return_value = httpx.Response(
        201,
        json={"id": 7, "user": {"login": "auto-coder[bot]", "id": 101}},
        request=request,
    )

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        client.add_comment_to_issue("owner/repo", 42, "provider link")

    sent = transport.request.call_args
    assert sent.kwargs["method"].upper() == "POST"
    assert sent.kwargs["url"] == "https://api.github.com/repos/owner/repo/issues/42/comments"
    assert sent.kwargs["headers"]["Authorization"] == "Bearer installation-one"
    assert sent.kwargs["json"] == {"body": "provider link"}


def test_controller_branch_origin_without_body_marker_keeps_local_classification():
    identity = ControllerIdentity("auto-coder[bot]", account_id=101, app_id=7)
    pr = {
        "user": {"login": "auto-coder[bot]", "id": 101},
        "body": "",
        "head": {"ref": "issue-123"},
    }

    assert _is_dependabot_pr(pr, identity) is False
    assert _is_local_llm_pr(pr, identity) is True


def test_issue_management_mutations_select_repository_installation_capabilities():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    api = Mock()
    api.issues.create.return_value.number = 7

    with patch.object(client, "api_for", return_value=api) as api_for:
        client.create_issue("owner/repo", "Title", "Body")
        client.close_issue("owner/repo", 7, "done")
        client.reopen_issue("owner/repo", 7)
        client.close_pr("owner/repo", 8, "done")
        client.add_comment_to_pr("owner/repo", 8, "status")
        client.add_labels("owner/repo", 7, ["managed"])
        client.remove_labels("owner/repo", 7, ["managed"])

    requested = [call.kwargs["required_permissions"] for call in api_for.call_args_list]
    assert requested == [
        {"issues": "write"},
        {"issues": "write"},
        {"issues": "write"},
        {"pull_requests": "write", "issues": "write"},
        {"issues": "write"},
        {"issues": "write"},
        {"issues": "write"},
    ]


def test_strict_relationship_mutations_send_renewed_installation_credentials(monkeypatch):
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    sent = []

    def wire(_transport, request):
        sent.append(request)
        return httpx.Response(201, json={}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
    client.mutate_blocked_by_strict("owner/repo", 42, 100, add=True)
    client.add_sub_issue_strict("owner/repo", 42, 43, 101)

    assert [request.headers["Authorization"] for request in sent] == ["Bearer installation-one", "Bearer installation-two"]
    assert [request.url.path for request in sent] == [
        "/repos/owner/repo/issues/42/dependencies/blocked_by",
        "/repos/owner/repo/issues/42/sub_issues",
    ]
    assert provider.requests == [("owner/repo", {"issues": "write"})] * 2


def test_merge_entry_and_rejection_recheck_use_installation_pr_reads(tmp_path):
    from auto_coder.merge_operation_state import MergeOperationStore
    from auto_coder.pr_processor import _merge_pr
    from auto_coder.util.github_request_outcome import (
        DeliveryCertainty,
        GitHubApiOutcome,
        GitHubRequestContext,
        GitHubRequestError,
        GitHubRequestOutcome,
        GitHubResponseMetadata,
        RequestProvenance,
    )

    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    head_sha = "a" * 40
    install_pr_history(client, head_sha)
    pr = {
        "number": 7,
        "user": {"login": "developer"},
        "head": {"ref": "feature", "sha": head_sha},
        "mergeable": True,
    }
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")
    transport = Mock()
    transport.request.side_effect = [
        httpx.Response(200, json=pr, request=request),
        httpx.Response(200, json=pr, request=request),
    ]

    terminal_api = Mock()
    context = GitHubRequestContext(
        operation_id="op",
        attempt_id="attempt",
        subsystem="test",
        api_origin="https://api.github.com",
        method="PUT",
        kind="mutation",
        endpoint_template="/pulls/{n}/merge",
    )
    outcome = GitHubRequestOutcome(
        context=context,
        status=405,
        classification=GitHubApiOutcome.REMOTE_ERROR,
        provenance=RequestProvenance.NETWORK,
        delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED,
        metadata=GitHubResponseMetadata(),
        elapsed_ms=1.0,
        message="Method Not Allowed",
    )
    terminal_api.pulls.merge.side_effect = GitHubRequestError(outcome)
    store = MergeOperationStore(db_path=tmp_path / "merge-operations.db")

    with (
        patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport),
        patch("auto_coder.merge_operation_adapter.get_ghapi_client", return_value=terminal_api),
        patch("auto_coder.merge_operation_state.get_merge_operation_store", return_value=store),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._get_allowed_merge_methods", return_value=["--squash"]),
        patch("auto_coder.pr_processor._trigger_fallback_for_pr_failure"),
    ):
        assert _merge_pr("owner/repo", 7, {}, AutomationConfig(), github_client=client) is False

    assert [call.kwargs["headers"]["Authorization"] for call in transport.request.call_args_list] == ["Bearer installation-one", "Bearer installation-two"]
    assert provider.requests == [
        ("owner/repo", {"pull_requests": "read"}),
        ("owner/repo", {"contents": "write"}),
        ("owner/repo", {"pull_requests": "read"}),
    ]


def test_mergeability_refresh_uses_injected_installation_pr_read():
    from auto_coder.pr_processor import _get_mergeable_state

    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")
    transport.request.return_value = httpx.Response(
        200,
        json={"number": 7, "mergeable": False, "mergeStateStatus": "dirty"},
        request=request,
    )

    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        result = _get_mergeable_state(
            "owner/repo",
            {"number": 7, "mergeable": None},
            AutomationConfig(),
            client,
        )

    assert result == {"mergeable": False, "merge_state_status": "dirty"}
    assert transport.request.call_args.kwargs["headers"]["Authorization"] == "Bearer installation-one"
    assert provider.requests == [("owner/repo", {"pull_requests": "read"})]


def test_controller_local_merge_does_not_enter_dependency_approval(tmp_path):
    from auto_coder.merge_operation_state import MergeOperationStore
    from auto_coder.pr_processor import _merge_pr

    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    head_sha = "b" * 40
    install_pr_history(client, head_sha)
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")
    transport = Mock()
    transport.request.return_value = httpx.Response(
        200,
        json={
            "number": 7,
            "user": {"login": "auto-coder[bot]"},
            "body": "<!-- auto-coder -->",
            "head": {"ref": "issue-7", "sha": head_sha},
        },
        request=request,
    )
    terminal_api = Mock()
    terminal_api.pulls.merge.return_value = {"merged": True, "sha": "merged"}
    store = MergeOperationStore(db_path=tmp_path / "merge-operations.db")

    with (
        patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport),
        patch("auto_coder.merge_operation_adapter.get_ghapi_client", return_value=terminal_api),
        patch("auto_coder.merge_operation_state.get_merge_operation_store", return_value=store),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor._close_linked_issues"),
    ):
        assert _merge_pr("owner/repo", 7, {}, AutomationConfig(), github_client=client) is True

    terminal_api.pulls.create_review.assert_not_called()
    terminal_api.pulls.merge.assert_called_once_with("owner", "repo", 7, merge_method="squash", sha=head_sha)


def test_personal_provider_merge_uses_legacy_token_without_reviewer_auth(tmp_path):
    from auto_coder.github_controller_auth import PersonalControllerAuth
    from auto_coder.merge_operation_state import EffectName, MergeOperationIdentity, MergeOperationStore
    from auto_coder.pr_processor import _merge_pr

    head_sha = "c" * 40
    provider = PersonalControllerAuth("owner/repo", "personal-token", httpx.Client(), "https://api.github.com")
    provider._identity = ControllerIdentity("person", account_id=42)
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    install_pr_history(client, head_sha)
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls/7")
    transport = Mock()
    transport.request.return_value = httpx.Response(200, json={"number": 7, "user": {"login": "human"}, "head": {"ref": "topic", "sha": head_sha}}, request=request)
    terminal_api = Mock()
    terminal_api.pulls.merge.return_value = {"merged": True, "sha": "merged"}
    store = MergeOperationStore(db_path=tmp_path / "merge-operations.db")

    with (
        patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport),
        patch("auto_coder.merge_operation_adapter.get_ghapi_client", return_value=terminal_api) as mutation_client,
        patch("auto_coder.merge_operation_state.get_merge_operation_store", return_value=store),
        patch("auto_coder.pr_processor._is_pr_review_thread_gate_enabled", return_value=False),
        patch("auto_coder.pr_processor.resolve_reviewer_app_identity", side_effect=AssertionError("reviewer not needed")),
        patch("auto_coder.pr_processor._close_linked_issues"),
    ):
        assert _merge_pr("owner/repo", 7, {}, AutomationConfig(), github_client=client) is True

    mutation_client.assert_called_once_with("personal-token")
    terminal_api.pulls.merge.assert_called_once_with("owner", "repo", 7, merge_method="squash", sha=head_sha)
    assert store.get(MergeOperationIdentity("https://api.github.com", "owner/repo", 7)).effect(EffectName.MERGE).sender_binding is None


def test_strict_open_pr_discovery_renews_credentials_on_each_page():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    sent = []
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls")
    responses = iter(
        [
            httpx.Response(200, json=[{"number": 1}], headers={"Link": '<https://api.github.com/repos/owner/repo/pulls?page=2>; rel="next"'}, request=request),
            httpx.Response(200, json=[{"number": 2}], request=request),
        ]
    )

    def send(*args, **kwargs):
        sent.append(kwargs["headers"].get("Authorization"))
        return next(responses)

    with patch("auto_coder.util.gh_cache._strict_request", side_effect=send):
        assert client.get_open_pull_requests_strict("owner/repo") == [{"number": 1}, {"number": 2}]
    assert sent == ["Bearer installation-one", "Bearer installation-two"]
    assert provider.requests == [("owner/repo", {"pull_requests": "read"})] * 2


def test_issue_comment_update_uses_scoped_credential():
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    transport = Mock()
    request = httpx.Request("PATCH", "https://api.github.com/repos/owner/repo/issues/comments/9")
    transport.request.return_value = httpx.Response(200, json={"id": 9}, request=request)
    with patch("auto_coder.util.gh_cache.get_caching_client", return_value=transport):
        client.update_comment_for_issue("owner/repo", 9, "updated")
    assert transport.request.call_args.kwargs["headers"]["Authorization"] == "Bearer installation-one"
    assert provider.requests == [("owner/repo", {"issues": "write"})]


def test_codex_observation_uses_scoped_open_pr_discovery(tmp_path, monkeypatch):
    from auto_coder.codex_observation import PullRequestPresence
    from tests.test_codex_observation import make_service, wham_response

    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository="owner/repo")
    request = httpx.Request("GET", "https://api.github.com/repos/owner/repo/pulls")
    response = httpx.Response(200, json=[], request=request)
    with (
        patch.object(client, "get_issue_dispatch_snapshot_strict", return_value={"number": 1863, "state": "open"}),
        patch.object(client, "get_issue_timeline_strict", return_value=[]),
        patch("auto_coder.util.gh_cache._strict_request", return_value=response) as send,
    ):
        result, _ = make_service(tmp_path, client, wham_response())
    assert result.pull_request.presence is PullRequestPresence.NO_MATCHING_PR
    assert send.call_args.kwargs["headers"]["Authorization"] == "Bearer installation-one"
    assert provider.requests == [("owner/repo", {"pull_requests": "read"})]
