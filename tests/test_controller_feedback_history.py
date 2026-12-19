"""Controller migration through native feedback readers and provider transports."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from auto_coder import pr_processor as processor
from auto_coder.claude_routine_client import ClaudeRoutineClient
from auto_coder.pr_processor import CloudTaskOrigin, CloudTaskOriginResolution
from auto_coder.util.gh_cache import GitHubClient, PullRequestRepairMetadata, ReviewThread, ReviewThreadComment
from tests.pr_automation_fakes import install_pr_history

REPOSITORY = "owner/repo"
PR_NUMBER = 42
HEAD = "a" * 40
TASK = "existing-session"
FINDING = "### Auto-Coder adversarial finding\n\nPreserve the exact controller operation evidence."


@dataclass
class FeedbackFixture:
    github: GitHubClient
    provider: ClaudeRoutineClient
    history_path: Path
    state_path: Path
    thread: ReviewThread
    pages: dict[int, object] = field(default_factory=lambda: {1: []})
    reads: list[int] = field(default_factory=list)
    provider_sends: list[str] = field(default_factory=list)
    publications: list[str] = field(default_factory=list)
    after_send: object = None

    @property
    def finding_identity(self) -> str:
        return processor._review_feedback_identity(f"{REPOSITORY}#{PR_NUMBER}:claude-routine:{TASK}:", self.thread, 0)

    def declare(self, logins: list[str] | None) -> None:
        body = "[github-app-auto-coder-controller]\napp_id = 77\n"
        if logins is not None:
            body += "[github-controller-identity-history]\nprior_logins = " + json.dumps(logins) + "\n"
        self.history_path.write_text(body)

    def receipt(self, identity: str | None = None, author: int = 10, body: str | None = None) -> dict:
        return {
            "id": 999,
            "body": body if body is not None else processor._cloud_review_feedback_markers([identity or self.finding_identity]),
            "user": {"id": author, "login": {10: "previous", 20: "current", 30: "other"}[author]},
        }

    def invoke(self, mode: str):
        data = {"number": PR_NUMBER, "state": "open", "body": "", "head": {"ref": "feature", "sha": HEAD}, "base": {"ref": "main"}, "user": {"login": "implementer"}}
        if mode == "ordinary":
            return processor._delegate_cloud_review_thread_repair(REPOSITORY, data, github_client=self.github, unresolved_threads=(self.thread,))
        return processor._send_adversarial_validation_feedback_to_cloud_task(REPOSITORY, data, HEAD, "NEEDS_FIX\n" + FINDING, self.github, (FINDING,))


@pytest.fixture
def feedback_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FeedbackFixture:
    history = Path.home() / ".auto-coder" / "owner" / "repo" / "config.toml"
    history.parent.mkdir(parents=True, exist_ok=True)
    github = GitHubClient("current-token")
    install_pr_history(github, HEAD)
    provider = ClaudeRoutineClient()
    thread = ReviewThread(id="PRRT_feedback", is_resolved=False, comments=[ReviewThreadComment(database_id=501, author_login="reviewer[bot]", author_id=90, body=FINDING)])
    fixture = FeedbackFixture(github, provider, history, tmp_path / "feedback.json", thread)
    fixture.declare(["previous"])

    class Accounts:
        def __init__(self, token: str):
            self.token = token

        def __call__(self, path: str, **kwargs):
            assert kwargs["headers"]["Cache-Control"] == "no-cache"
            if path == "/user":
                return {"login": "other" if self.token == "changed-token" else "current", "id": 30 if self.token == "changed-token" else 20}
            return {"login": path.rsplit("/", 1)[-1], "id": {"previous": 10, "other": 30}[path.rsplit("/", 1)[-1]]}

    def conversation(method: str, url: str, **kwargs):
        assert method == "GET"
        assert url.endswith(f"/issues/{PR_NUMBER}/comments")
        assert kwargs["headers"]["Cache-Control"] == "no-cache"
        page = kwargs["params"]["page"]
        fixture.reads.append(page)
        payload = fixture.pages[page]
        if isinstance(payload, Exception):
            raise payload
        headers = {}
        if page + 1 in fixture.pages:
            headers["Link"] = f'<{url}?per_page=100&page={page + 1}>; rel="next"'
        return httpx.Response(200, json=payload, headers=headers, request=httpx.Request("GET", url))

    def send(_task_id: str, message: str):
        fixture.provider_sends.append(message)
        return True

    monkeypatch.setattr("auto_coder.util.gh_cache.get_ghapi_client", Accounts)
    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", conversation)
    monkeypatch.setattr(github, "get_pull_request_repair_metadata_strict", lambda *_: PullRequestRepairMetadata(head_ref="feature", head_sha=HEAD, base_ref="main"))
    monkeypatch.setattr(github, "get_pr_review_threads_strict", lambda *_: [thread])
    monkeypatch.setattr(github, "add_comment_to_pr", lambda _repo, _pr, body: fixture.publications.append(body))
    monkeypatch.setattr(provider, "send_followup", send)
    monkeypatch.setattr(provider, "get_task", lambda *_: None)
    monkeypatch.setattr(processor, "_resolve_cloud_task_origin", lambda *_, review_route: CloudTaskOriginResolution(origin=CloudTaskOrigin("claude-routine", TASK, provider, review_route=review_route)))
    monkeypatch.setattr(processor, "_read_review_repair_routing_metadata", lambda *_: None)
    monkeypatch.setattr(processor, "_cloud_review_repair_state_path", lambda *_: fixture.state_path)
    return fixture


@pytest.mark.parametrize("mode", ["ordinary", "adversarial"])
def test_prior_controller_receipt_on_later_native_page_suppresses_resend(feedback_fixture: FeedbackFixture, mode: str):
    f = feedback_fixture
    f.pages = {1: [{"id": index, "body": "Unrelated discussion", "user": {"id": 40, "login": "reader"}} for index in range(1, 101)], 2: [f.receipt()]}
    f.invoke(mode)
    assert f.reads == [1, 2]
    assert f.provider_sends == []


@pytest.mark.parametrize("mode", ["ordinary", "adversarial"])
def test_unreadable_later_conversation_page_never_dispatches_provider(feedback_fixture: FeedbackFixture, mode: str):
    f = feedback_fixture
    f.pages = {
        1: [{"id": 1, "body": "Discussion", "user": {"id": 40, "login": "reader"}}],
        2: OSError("native conversation unavailable"),
    }

    result = f.invoke(mode)

    assert f.reads == [1, 2]
    assert f.provider_sends == []
    assert f.publications == []
    assert any("unavailable" in action for action in result)


@pytest.mark.parametrize("mode", ["ordinary", "adversarial"])
@pytest.mark.parametrize("exact", [True, False])
def test_unknown_controller_history_blocks_only_matching_receipt(feedback_fixture: FeedbackFixture, mode: str, exact: bool):
    f = feedback_fixture
    f.declare(None)
    f.pages[1] = [f.receipt(identity=None if exact else "another-operation")]

    result = f.invoke(mode)

    if exact:
        assert f.provider_sends == []
        assert f.publications == []
        assert any("historical" in action for action in result)
    else:
        assert len(f.provider_sends) == 1
