"""Authenticated, complete observations of the native routes around a direct PR merge."""

import json
from unittest.mock import Mock

import httpx
import pytest

from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.util.gh_cache import GitHubClient, PullRequestMergeRoutes

REPO = "Owner/Product"
HEAD = "a" * 40


def page(issues=(), *, total=None, cursor=None, auto=False, queued=False):
    return {
        "data": {
            "repository": {
                "nameWithOwner": REPO,
                "pullRequest": {
                    "repository": {"nameWithOwner": REPO},
                    "number": 27,
                    "headRefOid": HEAD,
                    "updatedAt": "2026-02-01T00:00:00Z",
                    "autoMergeRequest": {"__typename": "AutoMergeRequest"} if auto else None,
                    "mergeQueueEntry": {"__typename": "MergeQueueEntry"} if queued else None,
                    "closingIssuesReferences": {
                        "totalCount": len(issues) if total is None else total,
                        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
                        "nodes": [{"number": number, "repository": {"nameWithOwner": repo}} for repo, number in issues],
                    },
                },
            }
        }
    }


def reader(monkeypatch, pages):
    requests = []
    provider = Mock()
    provider.credential_for.return_value = ControllerCredential("scoped-token", "app", repository=REPO)

    def send(request):
        assert request.method == "POST" and str(request.url) == "https://api.github.com/graphql"
        assert request.headers["Authorization"].lower() == "bearer scoped-token"
        payload = json.loads(request.content)
        assert "closingIssuesReferences" in payload["query"] and "autoMergeRequest(includeStack: true)" in payload["query"] and "mergeQueueEntry" in payload["query"]
        requests.append(payload["variables"])
        value = pages[len(requests) - 1]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, int):
            return httpx.Response(value)
        return httpx.Response(200, json=value)

    def transport(*, subsystem):
        assert subsystem == "controller-strict"
        return httpx.Client(transport=httpx.MockTransport(send))

    monkeypatch.setattr("auto_coder.util.gh_cache.github_http_client", transport)
    return GitHubClient(auth_provider=provider, repository=REPO), provider, requests


@pytest.mark.parametrize("auto,queued", [(False, False), (True, False), (False, True), (True, True)])
def test_all_native_closers_and_async_routes_are_scoped_to_returned_head(monkeypatch, auto, queued):
    github, auth, requests = reader(monkeypatch, [page([(REPO, 4)], total=2, cursor="next", auto=auto, queued=queued), page([("Other/Specs", 4)], total=2, auto=auto, queued=queued)])
    result = github.get_pr_merge_routes_strict(REPO, 27)
    assert result == PullRequestMergeRoutes(REPO, 27, HEAD, (("Other/Specs", 4), (REPO, 4)), auto, queued)
    assert requests == [{"owner": "Owner", "name": "Product", "number": 27, "cursor": cursor} for cursor in (None, "next")]
    assert all(call.args == (REPO, {"issues": "read", "pull_requests": "read"}) for call in auth.credential_for.call_args_list)
    with pytest.raises(RuntimeError, match="binding mismatch"):
        github.get_pr_merge_routes_strict("Other/Repo", 27)
    assert len(requests) == 2


def test_empty_routes_are_positive_complete_native_evidence(monkeypatch):
    github, _, _ = reader(monkeypatch, [page()])
    assert github.get_pr_merge_routes_strict(REPO, 27) == PullRequestMergeRoutes(REPO, 27, HEAD, (), False, False)


@pytest.mark.parametrize("fault", ["outer-repo", "pr-repo", "number", "head", "queue-missing", "auto-malformed", "partial", "graphql-error", "node-missing", "node-repo", "boolean-number", "incomplete-page", "count", "cursor", "overlap", "head-drift", "update-drift", "route-drift", "count-drift"])
def test_unconfirmed_or_changing_routes_never_become_an_empty_set(monkeypatch, fault):
    first = page([(REPO, 1)], total=2, cursor="next")
    second = page([(REPO, 2)], total=2)
    repo = second["data"]["repository"]
    pr = repo["pullRequest"]
    connection = pr["closingIssuesReferences"]
    if fault == "outer-repo":
        repo["nameWithOwner"] = "Other/Product"
    elif fault == "pr-repo":
        pr["repository"] = {"nameWithOwner": "Other/Product"}
    elif fault == "number":
        pr["number"] = 28
    elif fault == "head":
        pr["headRefOid"] = "short"
    elif fault == "queue-missing":
        del pr["mergeQueueEntry"]
    elif fault == "auto-malformed":
        pr["autoMergeRequest"] = {}
    elif fault == "partial":
        pr["closingIssuesReferences"] = None
    elif fault == "graphql-error":
        second["errors"] = [{"message": "forbidden"}]
    elif fault == "node-missing":
        connection["nodes"] = [None]
    elif fault == "node-repo":
        connection["nodes"][0]["repository"] = {"nameWithOwner": "unqualified"}
    elif fault == "boolean-number":
        connection["nodes"][0]["number"] = True
    elif fault == "incomplete-page":
        del connection["pageInfo"]["hasNextPage"]
    elif fault == "count":
        connection["nodes"] = []
    elif fault == "cursor":
        connection["pageInfo"] = {"hasNextPage": True, "endCursor": "next"}
    elif fault == "overlap":
        connection["nodes"][0]["number"] = 1
    elif fault == "head-drift":
        pr["headRefOid"] = "b" * 40
    elif fault == "update-drift":
        pr["updatedAt"] = "2026-02-02T00:00:00Z"
    elif fault == "route-drift":
        pr["autoMergeRequest"] = {"__typename": "AutoMergeRequest"}
    else:
        connection["totalCount"] = 1
    github, _, requests = reader(monkeypatch, [first, second])
    with pytest.raises(RuntimeError):
        github.get_pr_merge_routes_strict(REPO, 27)
    assert len(requests) == 2


@pytest.mark.parametrize("failure,exception", [(503, httpx.HTTPStatusError), (httpx.ConnectError("connection interrupted"), httpx.ConnectError)])
def test_second_page_network_failure_propagates(monkeypatch, failure, exception):
    github, _, _ = reader(monkeypatch, [page([(REPO, 1)], total=2, cursor="next"), failure])
    with pytest.raises(exception):
        github.get_pr_merge_routes_strict(REPO, 27)


def test_repository_and_branch_reads_use_their_own_installation_and_scopes(monkeypatch):
    product, planning = "owner/product", "owner/planning"
    observations = []
    providers = {}

    def send(request):
        repository = "/".join(request.url.path.split("/")[2:4])
        expected = "product-token" if repository == product else "planning-token"
        assert request.headers["Authorization"] == f"Bearer {expected}"
        assert request.headers["Cache-Control"] == "no-cache"
        observations.append(request.url.path)
        if "/branches/" in request.url.path:
            return httpx.Response(200, json={"name": "main", "commit": {"sha": ("a" if repository == product else "b") * 40}})
        return httpx.Response(200, json={"full_name": repository, "id": 40 if repository == product else 41})

    with httpx.Client(transport=httpx.MockTransport(send)) as business:
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: business)
        for repository in (product, planning):
            provider = Mock()
            provider.credential_for.return_value = ControllerCredential(repository.split("/")[1] + "-token", "app", repository=repository)
            providers[repository] = GitHubClient(auth_provider=provider, repository=repository)
            assert providers[repository].get_repository(repository)["full_name"] == repository
            assert providers[repository].get_repository_branch(repository, "main")["commit"]["sha"] == ("a" if repository == product else "b") * 40
            assert [call.args for call in provider.credential_for.call_args_list] == [(repository, {"metadata": "read"}), (repository, {"contents": "read"})]
        with pytest.raises(RuntimeError, match="binding mismatch"):
            providers[product].get_repository(planning)
        with pytest.raises(RuntimeError, match="binding mismatch"):
            providers[product].get_repository_branch(planning, "main")
    assert observations == ["/repos/owner/product", "/repos/owner/product/branches/main", "/repos/owner/planning", "/repos/owner/planning/branches/main"]


def test_native_commit_messages_include_closing_directives_outside_the_pr_links(monkeypatch):
    count = 111
    head = f"{count:040x}"
    requests = []
    client = GitHubClient("token")
    pr = {"number": 27, "labels": [], "head": {"sha": head}, "base": {"sha": "a" * 40, "repo": {"full_name": REPO}}, "commits": count}

    def observe(method, url, **kwargs):
        assert method == "GET" and kwargs["headers"]["Authorization"] == "Bearer token"
        if url.endswith("/commits"):
            page = kwargs["params"]["page"]
            requests.append(page)
            numbers = range(1, 101) if page == 1 else range(101, count + 1)
            rows = [{"sha": f"{n:040x}", "commit": {"message": "Public change\n\nFixes Other/Private#99" if n == 105 else f"Commit {n}"}} for n in numbers]
        else:
            rows = pr
        return httpx.Response(200, json=rows, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", observe)
    messages = client.get_pr_commit_messages_strict(REPO, 27, head, count)
    assert len(messages) == count and messages[104] == "Public change\n\nFixes Other/Private#99"
    assert requests == [1, 2]
    with pytest.raises(ValueError, match="could not be confirmed"):
        client.get_pr_commit_messages_strict(REPO, 27, "b" * 40, count)
    with pytest.raises(ValueError, match="could not be confirmed"):
        client.get_pr_commit_messages_strict(REPO, 27, head, count - 1)
    pr["base"]["repo"]["full_name"] = "Other/Repo"
    with pytest.raises(ValueError, match="different or unavailable repository"):
        client.get_pr_commit_messages_strict(REPO, 27, head, count)
    with pytest.raises(ValueError, match="enumerable"):
        client.get_pr_commit_messages_strict(REPO, 27, head, 251)
    assert requests == [1, 2]
