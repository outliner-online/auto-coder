"""Exact-head no-publication evidence uses complete, fresh REST pages."""

import httpx
import pytest

from auto_coder.util.gh_cache import GitHubClient


def test_all_state_exact_head_read_follows_pages(monkeypatch):
    client = GitHubClient(token="offline")
    calls = []

    def request(method, url, **kwargs):
        assert method == "GET"
        query = httpx.URL(url).params
        assert query["state"] == "all"
        assert query["head"] == "owner:issue-3172/task"
        calls.append(url)
        headers = {"link": '<https://api.github.com/repos/owner/repo/pulls?state=all&head=owner%3Aissue-3172%2Ftask&per_page=100&page=2>; rel="next"'} if len(calls) == 1 else {}
        return httpx.Response(200, json=[{"number": 1 if len(calls) == 1 else 2, "state": "closed"}], headers=headers, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", request)
    assert client.get_pull_requests_for_head_strict("owner/repo", "owner/repo", "issue-3172/task") == [{"number": 1, "state": "closed"}, {"number": 2, "state": "closed"}]
    assert len(calls) == 2


@pytest.mark.parametrize("failure", ["permission", "malformed", "loop"])
def test_failed_exact_head_pages_never_prove_absence(monkeypatch, failure):
    client = GitHubClient(token="offline")

    def request(method, url, **kwargs):
        status = 403 if failure == "permission" else 200
        payload = {} if failure == "malformed" else []
        headers = {"link": f'<{url}>; rel="next"'} if failure == "loop" else {}
        return httpx.Response(status, json=payload, headers=headers, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", request)
    with pytest.raises((httpx.HTTPStatusError, RuntimeError)):
        client.get_pull_requests_for_head_strict("owner/repo", "owner/repo", "issue-3172")
