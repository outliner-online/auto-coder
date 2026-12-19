"""Native REST review JSON must survive normalization and completeness checks."""

from types import SimpleNamespace

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.github_app_reviewer import ReviewerAppIdentity
from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.util import gh_cache

REPO = "owner/repo"
HEAD = "a" * 40
BODY = f"<!-- auto-coder-adversarial-validation:v11:{HEAD} -->\n## Auto-Coder adversarial validation: NEEDS_FIX\n"


@pytest.fixture
def raw_review_reader(monkeypatch):
    """Use the production reader/normalizer over paged synthetic HTTP JSON."""
    pages = {}
    requests = []

    def respond(request):
        assert request.method == "GET" and request.url.path == "/repos/owner/repo/pulls/5746/reviews"
        assert request.url.params["per_page"] == "100"
        page = int(request.url.params["page"])
        requests.append(page)
        return httpx.Response(200, json=pages.get(page, []))

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:

        def list_reviews(owner, repo, pr_number, *, per_page, page):
            response = transport.get(f"https://api.github.test/repos/{owner}/{repo}/pulls/{pr_number}/reviews", params={"per_page": per_page, "page": page})
            response.raise_for_status()
            return response.json()

        api = SimpleNamespace(pulls=SimpleNamespace(list_reviews=list_reviews))
        client = gh_cache.GitHubClient("synthetic-token")
        monkeypatch.setattr(client, "_auth_provider", object())
        monkeypatch.setattr(client, "api_for", lambda *_args, **_kwargs: api)
        monkeypatch.setattr(client, "_credential_for", lambda *_args: ControllerCredential("synthetic-token", "personal", repository=REPO))
        monkeypatch.setattr(gh_cache, "_strict_request", lambda method, url, **kwargs: transport.request(method, url, **kwargs))
        yield client, pages, requests


def native_review(commit_id=HEAD):
    return {"id": 41, "state": "CHANGES_REQUESTED", "body": BODY, "commit_id": commit_id, "submitted_at": "2026-12-06T00:00:00Z", "user": {"login": "auto-coder-reviewer[bot]"}}


@pytest.mark.parametrize("commit_id", [HEAD, "old-head", None])
def test_normalized_native_commit_controls_exact_current_verdict(raw_review_reader, commit_id):
    client, pages, requests = raw_review_reader
    pages[1] = [native_review(commit_id)]
    assert client.get_pr_reviews_strict(REPO, 5746, require_complete=True) == [native_review(commit_id)]
    report, error = pr_processor._find_authoritative_adversarial_review(client, REPO, 5746, HEAD, require_current_nonpass=True, reviewer_identity=ReviewerAppIdentity(login="auto-coder-reviewer[bot]", app_id=1))
    assert requests == [1, 1]
    if commit_id == HEAD:
        assert (report, error) == (BODY, None)
    else:
        assert report is None and error == "Repair-only delivery requires an exact current native REQUEST_CHANGES verdict"


def test_complete_review_read_rejects_bounded_partial_listing(raw_review_reader, monkeypatch):
    client, pages, requests = raw_review_reader
    monkeypatch.setattr(gh_cache, "COMMENTS_MAX_PAGES", 1)
    pages[1] = [{**native_review(), "id": index} for index in range(100)]
    # Default ordinary readers retain their existing bounded partial results.
    assert len(client.get_pr_reviews(REPO, 5746)) == 100
    assert len(client.get_pr_reviews_strict(REPO, 5746)) == 100
    assert pr_processor._find_authoritative_adversarial_review(client, REPO, 5746, HEAD, reviewer_identity=ReviewerAppIdentity(login="auto-coder-reviewer[bot]", app_id=1)) == (BODY, None)
    with pytest.raises(RuntimeError, match="Stopped fetching reviews for PR #5746 after 1 pages"):
        client.get_pr_reviews_strict(REPO, 5746, require_complete=True)
    report, error = pr_processor._find_authoritative_adversarial_review(client, REPO, 5746, HEAD, require_current_nonpass=True, reviewer_identity=ReviewerAppIdentity(login="auto-coder-reviewer[bot]", app_id=1))
    assert report is None and error == "Stopped fetching reviews for PR #5746 after 1 pages"
    assert requests == [1, 1, 1, 1, 1]


@pytest.mark.parametrize("last_page_size", [0, 1, 99])
def test_complete_review_read_accepts_observed_terminal_page(raw_review_reader, monkeypatch, last_page_size):
    client, pages, requests = raw_review_reader
    monkeypatch.setattr(gh_cache, "COMMENTS_MAX_PAGES", 2)
    pages[1] = [{**native_review(), "id": index} for index in range(100)]
    pages[2] = [{**native_review(), "id": 100 + index} for index in range(last_page_size)]
    reviews = client.get_pr_reviews_strict(REPO, 5746, require_complete=True)
    assert len(reviews) == 100 + last_page_size
    assert [review["id"] for review in reviews] == list(range(100 + last_page_size))
    assert all(review["commit_id"] == HEAD for review in reviews)
    assert requests == [1, 2]
