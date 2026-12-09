import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.auto_coder.linked_issue_closure import LinkedIssueClosureStore, NotificationState
from src.auto_coder.pr_processor import _close_linked_issues


class TraceIssues:
    def __init__(self):
        self.trace = []
        self.comments = []
        self.post_entered = threading.Event()
        self.release_post = threading.Event()
        self.lose_response = False

    def list_comments(self, owner, repo, issue, per_page=100):
        self.trace.append(("GET comments", issue))
        return list(self.comments)

    def create_comment(self, owner, repo, issue, body):
        self.trace.append(("POST comment", issue, body))
        self.post_entered.set()
        self.comments.append({"id": 7310742850, "body": body, "user": {"login": "auto-coder[bot]"}})
        self.release_post.wait(2)
        if self.lose_response:
            raise TimeoutError("response lost after acceptance")
        return {"id": 7310742850}

    def update(self, owner, repo, issue, state):
        self.trace.append(("PATCH issue", issue, state))
        return {"state": state}


class TraceClient:
    def __init__(self, issues):
        self.issues = issues
        self.pulls = SimpleNamespace(get=lambda *_: {"body": "Closes #2914", "merge_commit_sha": "c2440f2a892777f591451d13a6e4a61eb1c2fc76"})

    def api_for(self, *_args, **_kwargs):
        return self

    def get_authenticated_controller_identity(self):
        return SimpleNamespace(login="auto-coder[bot]")


def run_with(store, client):
    with patch("src.auto_coder.linked_issue_closure.LinkedIssueClosureStore", return_value=store):
        _close_linked_issues("outliner-online/auto-coder", 2967, client)


def test_concurrent_and_restarted_finalization_has_one_native_notification(tmp_path):
    store = LinkedIssueClosureStore(tmp_path / "closure.db")
    issues = TraceIssues()
    client = TraceClient(issues)
    first = threading.Thread(target=run_with, args=(store, client))
    first.start()
    assert issues.post_entered.wait(1)

    second = threading.Thread(target=run_with, args=(store, client))
    second.start()
    second.join(1)
    assert not second.is_alive()  # it reached the decision while POST was in flight
    issues.release_post.set()
    first.join(1)

    reconstructed = LinkedIssueClosureStore(tmp_path / "closure.db")
    run_with(reconstructed, client)
    assert [entry for entry in issues.trace if entry[0] == "POST comment"] == [("POST comment", 2914, "Closed by PR #2967")]
    assert [entry for entry in issues.trace if entry[0] == "PATCH issue"] == [("PATCH issue", 2914, "closed")]
    record = reconstructed.get("outliner-online/auto-coder", 2967, "c2440f2a892777f591451d13a6e4a61eb1c2fc76", 2914)
    assert record.state is NotificationState.DELIVERED
    assert record.issue_closed


def test_lost_response_waits_for_exact_native_receipt_and_can_finish_close(tmp_path):
    store = LinkedIssueClosureStore(tmp_path / "closure.db")
    issues = TraceIssues()
    issues.lose_response = True
    issues.release_post.set()
    client = TraceClient(issues)
    run_with(store, client)
    assert len([entry for entry in issues.trace if entry[0] == "POST comment"]) == 1

    # Missing and wrong-author readback are not evidence and never authorize replay.
    accepted = issues.comments[0]
    issues.comments = []
    run_with(LinkedIssueClosureStore(tmp_path / "closure.db"), client)
    issues.comments = [{**accepted, "user": {"login": "somebody-else"}}]
    run_with(LinkedIssueClosureStore(tmp_path / "closure.db"), client)
    assert len([entry for entry in issues.trace if entry[0] == "POST comment"]) == 1

    fixture = json.loads((Path(__file__).parent / "fixtures/linked_issue_closure/native_comment_receipt.json").read_text())
    issues.comments = [fixture]
    run_with(LinkedIssueClosureStore(tmp_path / "closure.db"), client)
    record = store.get("outliner-online/auto-coder", 2967, "c2440f2a892777f591451d13a6e4a61eb1c2fc76", 2914)
    assert record.state is NotificationState.DELIVERED
    assert record.comment_id == "7310742850"
    assert len([entry for entry in issues.trace if entry[0] == "POST comment"]) == 1
    assert len([entry for entry in issues.trace if entry[0] == "PATCH issue"]) == 1


def test_accounted_notification_allows_unfinished_close_without_other_writes(tmp_path):
    store = LinkedIssueClosureStore(tmp_path / "closure.db")
    issues = TraceIssues()
    issues.release_post.set()
    client = TraceClient(issues)
    assert store.reserve_notification("outliner-online/auto-coder", 2967, "c2440f2a892777f591451d13a6e4a61eb1c2fc76", 2914)
    store.record_delivery("outliner-online/auto-coder", 2967, "c2440f2a892777f591451d13a6e4a61eb1c2fc76", 2914, "7310742850")

    run_with(LinkedIssueClosureStore(tmp_path / "closure.db"), client)

    assert issues.trace == [("PATCH issue", 2914, "closed")]
    assert store.get("outliner-online/auto-coder", 2967, "c2440f2a892777f591451d13a6e4a61eb1c2fc76", 2914).issue_closed
