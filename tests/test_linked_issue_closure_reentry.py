import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.auto_coder.linked_issue_closure import CloseState, LinkedIssueClosureStore, NotificationState
from src.auto_coder.pr_processor import _close_linked_issues, _finalize_merge_success

REPOSITORY = "outliner-online/auto-coder"
PR_NUMBER = 2967
ISSUE_NUMBER = 2914
MERGE_SHA = "c2440f2a892777f591451d13a6e4a61eb1c2fc76"


class TraceIssues:
    def __init__(self):
        self.trace = []
        self.comments = []
        self.state = "open"
        self.notification_decision = threading.Event()
        self.lose_comment_response = False
        self.lose_close_response = False

    def list_comments(self, owner, repo, issue, per_page=100):
        self.trace.append(("GET comments", issue))
        self.notification_decision.set()
        return list(self.comments)

    def create_comment(self, owner, repo, issue, body):
        self.trace.append(("POST comment", issue, body))
        self.comments.append({"id": 7310742850, "body": body, "user": {"login": "auto-coder[bot]"}})
        if self.lose_comment_response:
            raise TimeoutError("comment response lost after acceptance")
        return {"id": 7310742850}

    def get(self, owner, repo, issue):
        self.trace.append(("GET issue", issue))
        return {"state": self.state}

    def update(self, owner, repo, issue, state):
        self.trace.append(("PATCH issue", issue, state))
        self.state = state
        if self.lose_close_response:
            raise TimeoutError("close response lost after acceptance")
        return {"state": state}


class TraceClient:
    def __init__(self, issues):
        self.issues = issues
        self.pulls = SimpleNamespace(get=lambda *_: {"body": "Closes #2914", "merge_commit_sha": MERGE_SHA})

    def api_for(self, *_args, **_kwargs):
        return self

    def get_authenticated_controller_identity(self):
        return SimpleNamespace(login="auto-coder[bot]")


def run_close(store, client):
    with patch("src.auto_coder.linked_issue_closure.LinkedIssueClosureStore", return_value=store):
        _close_linked_issues(REPOSITORY, PR_NUMBER, client)


def run_finalizer(client):
    assert _finalize_merge_success(REPOSITORY, PR_NUMBER, "squash", client)


def finalize_with_store(store, client):
    result = SimpleNamespace(permitted_to_finalize=True, status="unmanaged", decision=None)
    policy = SimpleNamespace(reconcile=lambda *_: result)
    with (
        patch("src.auto_coder.linked_issue_closure.LinkedIssueClosureStore", return_value=store),
        patch("src.auto_coder.specification_product_merge.product_merge_policy", return_value=policy),
    ):
        run_finalizer(client)


class PausingReservationStore(LinkedIssueClosureStore):
    """Pause the first entrant after its durable claim but before transport."""

    def __init__(self, db_path):
        super().__init__(db_path)
        self.claim_committed = threading.Event()
        self.release_sender = threading.Event()
        self._pause_once = True

    def reserve_notification(self, repository, pr_number, merge_commit_sha, issue_number):
        reserved = super().reserve_notification(repository, pr_number, merge_commit_sha, issue_number)
        if reserved and self._pause_once:
            self._pause_once = False
            self.claim_committed.set()
            self.release_sender.wait(2)
        return reserved


def test_production_merge_finalizer_fences_overlap_before_first_post_and_restarts(tmp_path):
    store = PausingReservationStore(tmp_path / "closure.db")
    issues = TraceIssues()
    client = TraceClient(issues)
    result = SimpleNamespace(permitted_to_finalize=True, status="unmanaged", decision=None)
    policy = SimpleNamespace(reconcile=lambda *_: result)
    with (
        patch("src.auto_coder.linked_issue_closure.LinkedIssueClosureStore", return_value=store),
        patch("src.auto_coder.specification_product_merge.product_merge_policy", return_value=policy),
    ):
        first = threading.Thread(target=run_finalizer, args=(client,))
        first.start()
        assert store.claim_committed.wait(1)
        assert not [entry for entry in issues.trace if entry[0] == "POST comment"]

        second = threading.Thread(target=run_finalizer, args=(client,))
        second.start()
        assert issues.notification_decision.wait(1)  # second entrant reached the decision before transport
        assert not [entry for entry in issues.trace if entry[0] == "POST comment"]
        store.release_sender.set()
        first.join(1)
        second.join(1)
        assert not first.is_alive() and not second.is_alive()

    reconstructed = LinkedIssueClosureStore(tmp_path / "closure.db")
    finalize_with_store(reconstructed, client)
    writes = [entry for entry in issues.trace if entry[0] in {"POST comment", "PATCH issue", "POST approval", "PUT merge"}]
    assert writes == [("POST comment", ISSUE_NUMBER, "Closed by PR #2967"), ("PATCH issue", ISSUE_NUMBER, "closed")]
    record = reconstructed.get(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER)
    assert record.state is NotificationState.DELIVERED
    assert record.close_state is CloseState.CLOSED


def test_production_lost_comment_response_reconstructs_until_exact_native_receipt(tmp_path):
    store = LinkedIssueClosureStore(tmp_path / "closure.db")
    issues = TraceIssues()
    issues.lose_comment_response = True
    client = TraceClient(issues)

    # GitHub accepts the production finalizer's POST, but its native response is lost.
    finalize_with_store(store, client)
    accepted = issues.comments[0]
    record = store.get(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER)
    assert record.state is NotificationState.DELIVERY_UNKNOWN
    assert record.close_state is CloseState.CLOSED
    assert [entry for entry in issues.trace if entry[0] == "POST comment"] == [("POST comment", ISSUE_NUMBER, "Closed by PR #2967")]

    # Reconstructed production reentry cannot infer non-delivery from missing or
    # wrong-author readback and must not replay the accepted notification.
    issues.lose_comment_response = False
    issues.comments = []
    finalize_with_store(LinkedIssueClosureStore(tmp_path / "closure.db"), client)
    assert store.get(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER).state is NotificationState.DELIVERY_UNKNOWN
    issues.comments = [{**accepted, "user": {"login": "somebody-else"}}]
    finalize_with_store(LinkedIssueClosureStore(tmp_path / "closure.db"), client)
    assert store.get(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER).state is NotificationState.DELIVERY_UNKNOWN

    fixture = json.loads((Path(__file__).parent / "fixtures/linked_issue_closure/native_comment_receipt.json").read_text())
    issues.comments = [fixture]
    finalize_with_store(LinkedIssueClosureStore(tmp_path / "closure.db"), client)
    record = store.get(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER)
    assert record.state is NotificationState.DELIVERED
    assert record.comment_id == "7310742850"
    writes = [entry for entry in issues.trace if entry[0] in {"POST comment", "PATCH issue", "POST approval", "PUT merge"}]
    assert writes == [("POST comment", ISSUE_NUMBER, "Closed by PR #2967"), ("PATCH issue", ISSUE_NUMBER, "closed")]


def delivered_store(tmp_path):
    store = LinkedIssueClosureStore(tmp_path / "closure.db")
    assert store.reserve_notification(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER)
    store.record_delivery(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER, "7310742850")
    return store


def test_interrupted_close_claim_observes_open_issue_and_safely_retries(tmp_path):
    store = delivered_store(tmp_path)
    assert store.reserve_close(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER)  # worker stops before PATCH
    issues = TraceIssues()

    finalize_with_store(LinkedIssueClosureStore(tmp_path / "closure.db"), TraceClient(issues))

    writes = [entry for entry in issues.trace if entry[0] in {"POST comment", "PATCH issue", "POST approval", "PUT merge"}]
    assert issues.trace == [("GET issue", ISSUE_NUMBER), ("PATCH issue", ISSUE_NUMBER, "closed")]
    assert writes == [("PATCH issue", ISSUE_NUMBER, "closed")]
    assert store.get(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER).close_state is CloseState.CLOSED


def test_lost_close_response_is_settled_by_native_state_without_replay(tmp_path):
    store = delivered_store(tmp_path)
    issues = TraceIssues()
    issues.lose_close_response = True
    client = TraceClient(issues)
    run_close(store, client)
    assert store.get(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER).close_state is CloseState.DELIVERY_UNKNOWN

    run_close(LinkedIssueClosureStore(tmp_path / "closure.db"), client)

    assert issues.trace == [("PATCH issue", ISSUE_NUMBER, "closed"), ("GET issue", ISSUE_NUMBER)]
    assert store.get(REPOSITORY, PR_NUMBER, MERGE_SHA, ISSUE_NUMBER).close_state is CloseState.CLOSED
    assert not [entry for entry in issues.trace if entry[0] == "POST comment"]
