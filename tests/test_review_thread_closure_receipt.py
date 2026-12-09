"""Controlled GitHub integration regressions for replay-safe closure replies.

The transport retains remote effects even when their responses are lost. The
production readers, classification, ledger, resolver and mutation confirmations
remain in the causal path; no live GitHub or model execution is claimed.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event
from typing import Callable
from urllib.parse import unquote

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from auto_coder import pr_processor as processor
from auto_coder.adversarial_validator import ReviewThreadDisposition
from auto_coder.automation_config import AutomationConfig
from auto_coder.canonical_pr_blocker_ledger import BlockerAdmissionPayload, BlockerAlias, BlockerDisposition, CanonicalPRBlockerLedger, CorrectionScope, QualifiedRequirement
from auto_coder.controller_identity_history import controller_author_set_for_client
from auto_coder.github_controller_auth import select_controller_auth
from auto_coder.review_feedback_marker import REVIEW_ADDRESSED_MARKER
from auto_coder.review_thread_closure_receipt import ClosureReceipt, ClosureReceiptError, closure_receipt_lock, format_receipt, observe_closure_receipt, put_receipt
from auto_coder.review_thread_validation import (
    STALE_BLOCKER_CLEARED_MARKER,
    STALE_BLOCKER_MARKER,
    StaleReviewThreadRegistry,
    StaleReviewThreadResolutionError,
    _find_github_stale_blockers,
    classify_review_threads,
    reopen_review_threads_after_publication_failure,
    resolve_addressed_review_threads,
    retry_pending_stale_review_thread_rollbacks,
    substantive_discussion_digest,
)
from auto_coder.util import gh_cache
from auto_coder.util.gh_cache import GitHubClient, create_controller_client

API_ORIGIN = "https://api.github.com"
REPOSITORY = "owner/repo"
PR_NUMBER = 5746
THREAD_ID = "PRRT_closure_receipt"
ROOT_ID = 411
REVIEWER_ID = 601
CONTROLLER_LOGIN = "auto-coder-controller[bot]"
HEAD = "1" * 40
NEXT_HEAD = "2" * 40
BASE = "3" * 40


@dataclass
class RemoteComment:
    database_id: int = 0
    body: str = ""
    login: str = CONTROLLER_LOGIN
    author_id: int = 701
    reply_to: int | None = ROOT_ID
    updated: int = 0

    def graphql_node(self):
        return {
            "databaseId": self.database_id,
            "body": self.body,
            "author": {"__typename": "Bot", "login": self.login, "databaseId": self.author_id},
            "createdAt": "2026-10-23T03:00:00Z",
            "updatedAt": f"2026-10-23T03:00:{self.updated:02d}Z",
            "replyTo": {"databaseId": self.reply_to} if self.reply_to is not None else None,
        }


def _initial_comments():
    return [
        RemoteComment(ROOT_ID, "REQ-001: The retry counter in src/retry.py does not reset.", "auto-coder-reviewer[bot]", REVIEWER_ID, None),
        RemoteComment(ROOT_ID + 1, f"Reset the retry counter in src/retry.py.\n{REVIEW_ADDRESSED_MARKER}", "implementation-agent[bot]", 702),
    ]


@dataclass
class ReviewThreadTransport:
    """A persistent external boundary, independent of controller reconstruction."""

    comments: list[RemoteComment] = field(default_factory=_initial_comments)
    controller_login: str = CONTROLLER_LOGIN
    controller_account_id: int = 701
    head: str = HEAD
    resolved: bool = False
    posts: list[str] = field(default_factory=list)
    patches: list[tuple[int, str]] = field(default_factory=list)
    effects: list[str] = field(default_factory=list)
    page_reads: list[int] = field(default_factory=list)
    lose_posts: int = 0
    lose_patches: int = 0
    lose_resolves: int = 0
    reject_patches: bool = False
    reject_unresolves: bool = False
    unresolve_attempts: int = 0
    fail_thread_reads: bool = False
    missing_thread: bool = False
    duplicate_thread: bool = False
    missing_page_cursor: bool = False
    page_size: int = 100
    move_head_after_resolve: bool = False
    before_create: Callable[[], None] | None = None
    before_resolve: Callable[[], None] | None = None
    before_unresolve: Callable[[], None] | None = None

    @property
    def users(self):
        return self

    @property
    def pulls(self):
        return self

    def get_authenticated(self):
        return {"login": self.controller_login, "id": self.controller_account_id}

    def __call__(self, path, *, verb, headers):
        assert verb == "GET" and headers["Cache-Control"] == "no-cache"
        if path == "/user":
            return self.get_authenticated()
        assert path.startswith("/users/")
        return self.get_by_username(unquote(path[len("/users/") :]))

    def get_by_username(self, login):
        if login.casefold() == CONTROLLER_LOGIN.casefold():
            return {"login": CONTROLLER_LOGIN, "id": 701}
        if login.casefold() == self.controller_login.casefold():
            return self.get_authenticated()
        raise RuntimeError("Configured historical account lookup is unavailable")

    def append_comment(self, body, *, login=CONTROLLER_LOGIN, author_id=701):
        comment = RemoteComment(max(item.database_id for item in self.comments) + 1, body, login, author_id)
        self.comments.append(comment)
        return comment

    def create_reply_for_review_comment(self, owner, repo, number, root, *, body):
        assert (owner, repo, number, root) == ("owner", "repo", PR_NUMBER, ROOT_ID)
        if self.before_create is not None:
            self.before_create()
        self.posts.append(body)
        self.effects.append("reply")
        comment = self.append_comment(body, login=self.controller_login, author_id=self.controller_account_id)
        if self.lose_posts:
            self.lose_posts -= 1
            raise RuntimeError("Reply accepted; response lost")
        return {"id": comment.database_id, "body": body}

    def update_review_comment(self, owner, repo, comment_id, *, body):
        assert (owner, repo) == ("owner", "repo")
        self.patches.append((comment_id, body))
        if self.reject_patches:
            raise RuntimeError("Comment update refused before send")
        target = next(comment for comment in self.comments if comment.database_id == comment_id)
        target.body = body
        target.updated += 1
        self.effects.append("patch")
        if self.lose_patches:
            self.lose_patches -= 1
            raise RuntimeError("Comment update accepted; response lost")
        return {"id": target.database_id, "body": body}

    def strict_request(self, method, url, **_kwargs):
        assert method == "GET"
        assert url == f"{API_ORIGIN}/repos/{REPOSITORY}/pulls/{PR_NUMBER}"
        return self._response(url, {"number": PR_NUMBER, "head": {"sha": self.head}, "base": {"sha": BASE}})

    @staticmethod
    def _response(url, data):
        return httpx.Response(200, json=data, request=httpx.Request("POST", url))

    def _comment_page(self, offset):
        end = min(len(self.comments), offset + self.page_size)
        self.page_reads.append(offset)
        more = end < len(self.comments)
        return {
            "nodes": [comment.graphql_node() for comment in self.comments[offset:end]],
            "pageInfo": {"hasNextPage": more, "endCursor": str(end) if more and not self.missing_page_cursor else None},
        }

    def caching_request(self, _client, method, url, **kwargs):
        assert method == "POST"
        payload = kwargs["json"]
        query = payload["query"]
        variables = payload.get("variables", {})
        if "unresolveReviewThread" in query:
            assert variables["threadId"] == THREAD_ID
            self.unresolve_attempts += 1
            if self.before_unresolve is not None:
                self.before_unresolve()
            if self.reject_unresolves:
                raise RuntimeError("Unresolve refused before send")
            self.effects.append("unresolve")
            self.resolved = False
            data = {"unresolveReviewThread": {"thread": {"id": THREAD_ID, "isResolved": False}}}
        elif "resolveReviewThread" in query:
            assert variables["threadId"] == THREAD_ID
            if self.before_resolve is not None:
                self.before_resolve()
            self.effects.append("resolve")
            self.resolved = True
            if self.move_head_after_resolve:
                self.head = NEXT_HEAD
                self.move_head_after_resolve = False
            if self.lose_resolves:
                self.lose_resolves -= 1
                raise RuntimeError("Resolve accepted; response lost")
            data = {"resolveReviewThread": {"thread": {"id": THREAD_ID, "isResolved": True}}}
        else:
            if self.fail_thread_reads:
                raise RuntimeError("Thread observation unavailable")
            if "node(id: $thread)" in query:
                assert variables["thread"] == THREAD_ID
                data = {"node": {"comments": self._comment_page(int(variables["cursor"]))}}
            else:
                assert variables["number"] == PR_NUMBER
                node = {"id": THREAD_ID, "isResolved": self.resolved, "isOutdated": False, "comments": self._comment_page(0)}
                nodes = [] if self.missing_thread else [node, node] if self.duplicate_thread else [node]
                data = {"repository": {"pullRequest": {"reviewThreads": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        return self._response(url, {"data": data})


@dataclass
class ReceiptScenario:
    transport: ReviewThreadTransport
    path: Path
    blocker_id: str
    next_attempt: int = 0

    def client(self):
        return GitHubClient("controlled-token")

    def ledger(self):
        return CanonicalPRBlockerLedger(db_path=self.path / "ledger.db")

    def registry(self):
        return StaleReviewThreadRegistry(path=self.path / "rollback.json")

    def claimed(self, client=None):
        client = client or self.client()
        snapshot = self.ledger().get_snapshot(API_ORIGIN, REPOSITORY, PR_NUMBER, require_retained_state=True)
        classification = classify_review_threads(
            client.get_pr_review_threads_strict(REPOSITORY, PR_NUMBER),
            {REVIEWER_ID},
            snapshot=snapshot,
            authenticated_controller_login=controller_author_set_for_client(client, REPOSITORY),
        )
        assert classification.blocking_unresolved_count == 0
        return classification.claimed

    def close(self, *, status="ADDRESSED", rationale="The reset in src/retry.py now runs before every retry.", claimed=None, client=None, registry=None):
        self.next_attempt += 1
        client = client or self.client()
        selected = self.claimed(client) if claimed is None else claimed
        return resolve_addressed_review_threads(
            client,
            REPOSITORY,
            PR_NUMBER,
            self.transport.head,
            selected,
            [
                ReviewThreadDisposition(
                    thread_id=THREAD_ID,
                    status=status,
                    rationale=rationale,
                    evidence="src/retry.py resets the counter before entering the retry loop; tests/test_retry.py exercises this boundary.",
                    discussion_evidence_digest=selected[0].discussion_evidence_digest,
                )
            ],
            stale_registry=registry or self.registry(),
            ledger=self.ledger(),
            base_sha=BASE,
            requirement_manifest_revision="contract-v1",
            review_attempt_id=f"attempt-{self.next_attempt}",
        )


@pytest.fixture
def receipt_scenario(monkeypatch, tmp_path):
    transport = ReviewThreadTransport()
    monkeypatch.setattr(gh_cache, "get_ghapi_client", lambda _token: transport)
    monkeypatch.setattr(gh_cache, "get_caching_client", lambda: transport)
    monkeypatch.setattr(gh_cache, "_caching_request", transport.caching_request)
    monkeypatch.setattr(gh_cache, "_strict_request", transport.strict_request)
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ledger = CanonicalPRBlockerLedger(db_path=tmp_path / "ledger.db")
    snapshot = ledger.initialize_namespace(API_ORIGIN, REPOSITORY, PR_NUMBER)
    blocker, _snapshot = ledger.admit_blocker(
        API_ORIGIN,
        REPOSITORY,
        PR_NUMBER,
        operation_id="admit-retry-counter",
        expected_ledger_revision=snapshot.ledger_revision,
        payload=BlockerAdmissionPayload(
            category="IMPLEMENTATION",
            qualified_requirements=(QualifiedRequirement(42, "REQ-001"),),
            authoritative_boundary="src/retry.py",
            incorrect_behavior_or_missing_invariant="The retry counter does not reset",
            required_correction_outcome="Reset the retry counter before each retry",
            evidence_needed="Production retry execution shows the counter reset",
            accepted_scope=CorrectionScope(description="Retry counter reset in src/retry.py"),
            aliases=(BlockerAlias(alias_type="github_root_comment", alias_value=str(ROOT_ID)), BlockerAlias(alias_type="github_thread", alias_value=THREAD_ID)),
            reviewed_head_sha=HEAD,
            observation_identity="retry-counter-finding",
        ),
        review_observation_identity="retry-counter-finding",
    )
    return ReceiptScenario(transport, tmp_path, blocker)


@pytest.fixture
def app_recovery(receipt_scenario, monkeypatch):
    """Compose production auth/client/recovery with synthetic GitHub evidence."""
    scenario = receipt_scenario
    key_path = scenario.path / "controller.pem"
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    config = scenario.path / ".auto-coder" / "owner" / "repo" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'[github-app-auto-coder-controller]\napp_id = 123\nprivate_key_path = "{key_path}"\n[github-controller-identity-history]\nprior_logins = []\n')
    account = {"login": CONTROLLER_LOGIN, "id": 701}
    issuance_requests = []
    issued_scopes = {}
    reads = []

    def wire(request):
        reads.append(request.url.path)
        if request.url.path == "/app":
            return httpx.Response(200, json={"id": 123, "slug": "auto-coder-controller"})
        if request.url.path.endswith("/installation"):
            assert request.url.path == f"/repos/{REPOSITORY}/installation"
            return httpx.Response(200, json={"id": 456})
        if request.url.path.endswith("/access_tokens"):
            body = json.loads(request.read())
            issuance_requests.append(body)
            permissions = body["permissions"]
            if "contents" in permissions and account.get("deny_contents"):
                return httpx.Response(422, json={"message": "Synthetic unavailable grant"})
            if "contents" in permissions and account.get("transient_issuance"):
                return httpx.Response(503, json={"message": "Synthetic temporary outage"})
            granted = dict(permissions)
            if "contents" in permissions and account.get("omit_contents"):
                granted.pop("contents")
            token = "synthetic-resolver" if "contents" in permissions else "synthetic-installation"
            issued_scopes[token] = granted
            return httpx.Response(201, json={"token": token, "expires_at": "2027-01-15T08:02:00Z", "permissions": granted, "repository_selection": "selected", "repositories": [{"full_name": REPOSITORY}]})
        assert request.url.path == f"/users/{CONTROLLER_LOGIN}"
        assert request.headers["Authorization"].removeprefix("Bearer ") in issued_scopes
        return httpx.Response(503 if account.get("unavailable") else 200, json=account)

    provider = select_controller_auth(REPOSITORY, home=scenario.path, client=httpx.Client(transport=httpx.MockTransport(wire)), clock=lambda: 1_800_000_000.0)
    client = create_controller_client(REPOSITORY, auth_provider=provider)

    def api(_token, **kwargs):
        if "credential_source" in kwargs:
            kwargs["credential_source"]()
        return scenario.transport

    monkeypatch.setattr(gh_cache, "get_ghapi_client", api)
    account["issuance_requests"] = issuance_requests
    account["issued_scopes"] = issued_scopes
    next_checks = []
    stages = []
    pr = {"number": PR_NUMBER, "head": {"sha": HEAD, "ref": "feature"}, "base": {"sha": BASE, "ref": "main"}, "state": "open"}
    monkeypatch.setattr(processor, "_reject_unsafe_codex_cloud_pr", lambda *_: processor.UnsafeCodexCloudPRResult(authoritative_pr_data=pr))
    monkeypatch.setattr(processor, "_record_pr_stage", lambda *args: stages.append(args))
    monkeypatch.setattr(processor, "_apply_review_adjudication_effects", lambda *_: (processor.PRActionList(), False))

    def next_check(**_kwargs):
        next_checks.append("ordinary-ci-check")
        raise RuntimeError("Synthetic stop at the next ordinary check")

    monkeypatch.setattr(processor, "check_github_actions_and_exit_if_in_progress", next_check)
    monkeypatch.setenv("AUTO_CODER_PR_REVIEW_THREAD_GATE", "true")
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(scenario.path / "invalidations.sqlite3"))

    def invoke():
        return processor._handle_pr_merge(client, REPOSITORY, pr, AutomationConfig(), {})

    return scenario, client, account, reads, next_checks, stages, invoke


@pytest.mark.parametrize("grant,confirmation", [("permitted", "exact"), ("denied", "exact"), ("insufficient", "exact"), ("transient", "exact"), ("permitted", "wrong-thread"), ("permitted", "missing-state")])
def test_ordinary_closure_requests_exact_resolver_scope(app_recovery, monkeypatch, grant, confirmation):
    """Real ordinary closure and App issuance, with independent remote scope enforcement."""
    scenario, client, account, _reads, _next_checks, _stages, _invoke = app_recovery
    account["deny_contents"] = grant == "denied"
    account["omit_contents"] = grant == "insufficient"
    account["transient_issuance"] = grant == "transient"
    mutations = []
    confirmations = []

    def boundary(transport, method, url, **kwargs):
        query = kwargs["json"]["query"]
        if "resolveReviewThread" in query:
            assert url == f"{API_ORIGIN}/graphql"
            assert kwargs["json"]["variables"] == {"threadId": THREAD_ID}
            token = kwargs["headers"]["Authorization"].split(" ", 1)[1]
            # Independent fake GitHub authority: the old PR-only scope must fail.
            assert account["issued_scopes"][token] == {"pull_requests": "write", "contents": "write"}
            mutations.append(THREAD_ID)
        response = scenario.transport.caching_request(transport, method, url, **kwargs)
        if "resolveReviewThread" in query:
            confirmations.append(response.json()["data"]["resolveReviewThread"]["thread"])
            if confirmation != "exact":
                thread = {"id": "other-thread", "isResolved": True} if confirmation == "wrong-thread" else {"id": THREAD_ID}
                return scenario.transport._response(url, {"data": {"resolveReviewThread": {"thread": thread}}})
        return response

    monkeypatch.setattr(gh_cache, "_caching_request", boundary)
    result = scenario.close(client=client)
    resolver_requests = [body for body in account["issuance_requests"] if "contents" in body["permissions"]]
    assert resolver_requests == [{"repositories": ["repo"], "permissions": {"contents": "write", "pull_requests": "write"}}]
    assert all(body["repositories"] == ["repo"] for body in account["issuance_requests"])
    assert {"repositories": ["repo"], "permissions": {"pull_requests": "write"}} in account["issuance_requests"]
    receipt = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert receipt is not None
    if grant == "permitted" and confirmation == "exact":
        assert result.resolved_thread_ids == (THREAD_ID,)
        assert result.unresolved_thread_ids == ()
        assert result.errors == ()
        assert mutations == [THREAD_ID]
        assert confirmations == [{"id": THREAD_ID, "isResolved": True}]
        assert scenario.transport.effects.count("resolve") == 1
        assert receipt.phase == "RESOLVED"
        assert not client.has_unresolved_review_threads(REPOSITORY, PR_NUMBER)
    elif grant != "permitted":
        assert result.resolved_thread_ids == ()
        assert result.unresolved_thread_ids == (THREAD_ID,)
        assert mutations == confirmations == []
        assert "resolve" not in scenario.transport.effects
        assert scenario.transport.resolved is False
        assert receipt.phase == "PENDING"
        assert client.has_unresolved_review_threads(REPOSITORY, PR_NUMBER)
        assert len(result.errors) == 1
        assert "requiring pull_requests:write and contents:write" in result.errors[0]
        assert "synthetic-resolver" not in result.errors[0]
        assert "synthetic-installation" not in result.errors[0]
        assert "refus" not in result.errors[0].lower()
    else:
        # A native effect with an inexact receipt cannot settle this closure.
        assert mutations == [THREAD_ID]
        assert result.resolved_thread_ids == ()
        assert result.unresolved_thread_ids == (THREAD_ID,)
        assert receipt.phase == "PENDING"
        assert len(result.errors) == 1
        assert f"did not confirm review thread {THREAD_ID} as resolved" in result.errors[0]


def test_app_provider_no_blockers_crosses_real_pr_recovery_gate(app_recovery):
    scenario, client, _account, reads, next_checks, stages, invoke = app_recovery
    scenario.transport.comments.clear()
    actions = invoke()
    assert next_checks == ["ordinary-ci-check"]
    identity = client.get_authenticated_controller_identity(REPOSITORY)
    assert (identity.login, identity.account_id, identity.app_id) == (CONTROLLER_LOGIN, 701, 123)
    assert reads.count(f"/users/{CONTROLLER_LOGIN}") == 2
    assert not any("registry could not be read" in action for action in actions)
    assert not any(stage[1] == "pr.review-thread-gate" for stage in stages)
    assert scenario.transport.effects == []


@pytest.mark.parametrize("bad_account", [{}, {"login": "other[bot]", "id": 701}, {"login": CONTROLLER_LOGIN}, *({"login": CONTROLLER_LOGIN, "id": value} for value in [0, -1, True, 701.0, "701", 123]), {"unavailable": True}])
def test_app_provider_rejected_proof_retains_receipt_then_recovers_same_reply(app_recovery, bad_account):
    scenario, client, account, _reads, next_checks, stages, invoke = app_recovery
    # Seed a real receipt through the existing closure producer, then model a
    # failed publication whose already-unresolved effect still needs cleanup.
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    original = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert original is not None
    remote = next(comment for comment in scenario.transport.comments if comment.database_id == original.comment_id)
    pending = replace(original, phase="ROLLBACK_REQUIRED")
    remote.body = format_receipt(pending)
    scenario.transport.resolved = False
    effects = list(scenario.transport.effects)
    before = remote.body
    account.clear()
    account.update(bad_account)

    actions = invoke()

    assert next_checks == []
    assert any("Closure receipt recovery is deferred" in action for action in actions)
    assert any(stage[1] == "pr.review-thread-gate" and stage[-1].get("phase") == "stale-rollback-registry" for stage in stages)
    assert all("synthetic-installation" not in action for action in actions)
    assert remote.body == before
    assert scenario.transport.effects == effects
    assert len(scenario.transport.posts) == 1

    account.clear()
    account.update(login=CONTROLLER_LOGIN, id=701)
    invoke()

    assert next_checks == ["ordinary-ci-check"]
    recovered = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert recovered == replace(original, phase="ROLLED_BACK")
    assert scenario.transport.effects == effects + ["patch"]
    assert len(scenario.transport.posts) == 1
    assert scenario.transport.patches[-1][0] == original.comment_id


def test_same_head_reopen_and_reconstruction_reuse_one_reply(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    assert first.resolved_thread_ids == (THREAD_ID,)
    assert scenario.transport.resolved is True

    reopened = reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())
    assert reopened == [THREAD_ID]
    assert scenario.transport.resolved is False

    second = scenario.close(rationale="A second independent evaluation confirms src/retry.py resets the counter.")
    assert second.resolved_thread_ids == (THREAD_ID,)
    assert scenario.transport.resolved is True
    assert scenario.transport.effects.count("resolve") == 2
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1
    assert scenario.transport.patches
    assert len({comment_id for comment_id, _body in scenario.transport.patches}) == 1


def test_reply_during_receipt_publication_revokes_canonical_acceptance(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()

    def add_counterexample():
        scenario.transport.before_create = None
        scenario.transport.comments.append(
            RemoteComment(
                ROOT_ID + 20,
                "The same-scope retry counterexample still fails.",
                "reviewer[bot]",
                999,
            )
        )

    scenario.transport.before_create = add_counterexample
    report = scenario.close(claimed=claimed)

    blocker = scenario.ledger().get_snapshot(API_ORIGIN, REPOSITORY, PR_NUMBER, require_retained_state=True).get_blocker(scenario.blocker_id)
    assert blocker is not None
    assert blocker.disposition == BlockerDisposition.OPEN
    assert report.accepted_closures == ()
    assert report.resolved_thread_ids == ()
    assert report.thread_outcomes[0].acceptance_state == "NOT_ACCEPTED"
    assert "resolve" not in scenario.transport.effects


@pytest.mark.parametrize("phase", ["PENDING", "RESOLVED"])
@pytest.mark.parametrize("next_status", ["STILL_VALID", "ADDRESSED"])
def test_resolved_receipt_reconciliation_rejects_intervening_discussion_edit(receipt_scenario, monkeypatch, phase, next_status):
    import auto_coder.pr_blocker_closure as closure

    scenario = receipt_scenario
    claimed = scenario.claimed()
    if phase == "PENDING":
        scenario.transport.lose_resolves = 1
    scenario.close(claimed=claimed)
    assert scenario.transport.resolved
    receipt = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert receipt is not None and receipt.phase == phase
    effects_before = list(scenario.transport.effects)
    original_observe = closure.observe_closure_receipt
    reads = 0
    counterexample = "The retry counter still fails after a subsequent attempt."

    def edit_before_reconciliation(*args, **kwargs):
        nonlocal reads
        reads += 1
        if reads == 2:
            scenario.transport.comments[1].body += "\n" + counterexample
        return original_observe(*args, **kwargs)

    monkeypatch.setattr(closure, "observe_closure_receipt", edit_before_reconciliation)
    replay = scenario.close(claimed=claimed)
    assert reads == 2
    assert replay.accepted_closures == ()
    assert replay.resolved_thread_ids == ()
    assert scenario.transport.effects == effects_before
    blocker = scenario.ledger().get_snapshot(API_ORIGIN, REPOSITORY, PR_NUMBER, require_retained_state=True).get_blocker(scenario.blocker_id)
    assert blocker is not None and blocker.disposition == BlockerDisposition.OPEN
    monkeypatch.setattr(closure, "observe_closure_receipt", original_observe)
    # The ordinary classifier intentionally excludes resolved threads. Use the
    # production retained-source revalidation entry point without reopening it.
    import auto_coder.pr_processor as processor

    monkeypatch.setattr(processor, "_resolve_eligible_review_thread_ids", lambda _repo: {REVIEWER_ID})
    current = processor._get_claimed_review_thread_state(scenario.client(), REPOSITORY, PR_NUMBER, revalidate_resolved_thread_ids=(THREAD_ID,)).claimed
    assert scenario.transport.resolved
    assert len(current) == 1
    assert counterexample in current[0].discussion
    next_result = scenario.close(status=next_status, claimed=current)
    if next_status == "STILL_VALID":
        assert next_result.accepted_closures == ()
        assert next_result.resolved_thread_ids == ()
    else:
        assert len(next_result.accepted_closures) == 1
        assert next_result.resolved_thread_ids == (THREAD_ID,)
        assert scenario.transport.effects.count("resolve") == effects_before.count("resolve")
        assert len(scenario.transport.posts) == 1


def test_confirmed_replay_does_not_mutate_github_again(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    assert scenario.close(claimed=claimed).resolved_thread_ids == (THREAD_ID,)
    previous_effects = list(scenario.transport.effects)

    replay = scenario.close(claimed=claimed, rationale="Different wording for the same verified src/retry.py correction.")

    assert replay.resolved_thread_ids == (THREAD_ID,)
    assert scenario.transport.effects == previous_effects
    assert len(scenario.transport.posts) == 1


@pytest.mark.parametrize("lost_response", ["lose_posts", "lose_patches", "lose_resolves"])
def test_accepted_lost_response_reconciles_after_reconstruction(receipt_scenario, lost_response):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    setattr(scenario.transport, lost_response, 1)
    first = scenario.close(claimed=claimed)
    if not first.resolved_thread_ids:
        assert first.unfinished_outcomes

    # Each invocation reconstructs the client, ledger and rollback registry.
    resumed = scenario.close(claimed=claimed)

    assert resumed.resolved_thread_ids == (THREAD_ID,)
    assert scenario.transport.resolved is True
    assert len(scenario.transport.posts) == 1
    assert len({comment_id for comment_id, _body in scenario.transport.patches}) <= 1


def test_pending_update_refusal_prevents_another_resolve(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())
    scenario.transport.reject_patches = True
    resolves_before = scenario.transport.effects.count("resolve")

    blocked = scenario.close(claimed=claimed)

    assert blocked.resolved_thread_ids == ()
    assert blocked.unfinished_outcomes
    assert scenario.transport.resolved is False
    assert scenario.transport.effects.count("resolve") == resolves_before
    assert len(scenario.transport.posts) == 1

    scenario.transport.reject_patches = False
    assert scenario.close(claimed=claimed).resolved_thread_ids == (THREAD_ID,)
    assert len(scenario.transport.posts) == 1


def test_same_head_close_waits_for_durable_rollback_cleanup(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    assert first.resolved_thread_ids == (THREAD_ID,)
    prior = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert prior is not None
    scenario.transport.reject_patches = True

    reopened = reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())

    assert reopened == [THREAD_ID]
    assert scenario.transport.resolved is False
    assert scenario.transport.effects.count("unresolve") == 1
    assert scenario.registry().marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {THREAD_ID: ROOT_ID}
    assert scenario.registry().receipt_operation_keys_for_pr(REPOSITORY, PR_NUMBER) == {THREAD_ID: prior.operation_key}
    scenario.transport.reject_patches = False
    effects_before = list(scenario.transport.effects)

    blocked = scenario.close(claimed=claimed)

    assert blocked.resolved_thread_ids == ()
    assert blocked.unfinished_outcomes
    assert scenario.transport.resolved is False
    assert scenario.transport.effects == effects_before
    assert scenario.registry().marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {THREAD_ID: ROOT_ID}

    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == []
    assert scenario.registry().marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {}
    assert scenario.registry().receipt_operation_keys_for_pr(REPOSITORY, PR_NUMBER) == {}
    assert scenario.transport.effects == effects_before + ["patch"]

    resumed = scenario.close(claimed=claimed)

    assert resumed.resolved_thread_ids == (THREAD_ID,)
    assert scenario.transport.resolved is True
    assert scenario.transport.effects.count("resolve") == 2
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1


@pytest.mark.parametrize("recovery_state", ["same_head", "changed_head", "already_unresolved"])
def test_failed_publication_rollback_survives_local_storage_loss(receipt_scenario, monkeypatch, recovery_state):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    assert first.resolved_thread_ids == (THREAD_ID,)
    registry = scenario.registry()

    def reject_local_write(*_args, **_kwargs):
        raise OSError("Rollback registry storage unavailable")

    monkeypatch.setattr(registry, "record_rollback_transition", reject_local_write)
    monkeypatch.setattr(registry, "record", reject_local_write)
    scenario.transport.reject_unresolves = True

    reopened = reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=registry)

    assert reopened == []
    assert scenario.transport.resolved is True
    assert scenario.transport.unresolve_attempts > 0
    assert scenario.registry().pending_for_pr(REPOSITORY, PR_NUMBER) == []
    assert scenario.registry().rollback_transitions_for_pr(REPOSITORY, PR_NUMBER) == {}
    obligation = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert obligation is not None
    assert obligation.phase == "ROLLBACK_REQUIRED"
    effects_before_replay = list(scenario.transport.effects)

    replay = scenario.close(claimed=claimed)

    assert replay.resolved_thread_ids == ()
    assert replay.unfinished_outcomes
    assert scenario.transport.effects == effects_before_replay
    assert observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt == obligation
    if recovery_state == "changed_head":
        scenario.transport.head = NEXT_HEAD
    fresh_registry = StaleReviewThreadRegistry(path=scenario.path / "restart-without-local-rollback.json")

    pending = retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=fresh_registry)

    assert pending == [THREAD_ID]
    assert scenario.transport.resolved is True
    assert len(scenario.transport.posts) == 1
    assert observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt == obligation
    scenario.transport.reject_unresolves = False
    if recovery_state == "already_unresolved":
        scenario.client().unresolve_review_thread(THREAD_ID)
    attempts_before_recovery = scenario.transport.unresolve_attempts
    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=fresh_registry) == []
    assert scenario.transport.resolved is False
    assert scenario.transport.unresolve_attempts == attempts_before_recovery + (0 if recovery_state == "already_unresolved" else 1)
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1
    assert "ROLLED_BACK" in next(comment.body for comment in scenario.transport.comments if comment.login == CONTROLLER_LOGIN)


def test_rejected_rollback_receipt_write_preserves_local_recovery(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    assert first.resolved_thread_ids == (THREAD_ID,)
    scenario.transport.reject_patches = True
    scenario.transport.reject_unresolves = True

    reopened = reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())

    assert reopened == []
    assert scenario.transport.resolved is True
    assert scenario.registry().pending_for_pr(REPOSITORY, PR_NUMBER) == [THREAD_ID]
    assert any("ROLLBACK_REQUIRED" in body for _comment_id, body in scenario.transport.patches)
    receipt = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert receipt is not None and receipt.phase == "RESOLVED"
    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == [THREAD_ID]
    assert scenario.transport.resolved is True
    scenario.transport.reject_patches = False
    scenario.transport.reject_unresolves = False

    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == []
    assert scenario.transport.resolved is False
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1
    assert scenario.registry().pending_for_pr(REPOSITORY, PR_NUMBER) == []


def test_old_cleanup_reports_newer_required_receipt_unfinished_when_unresolved(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    old_registry = scenario.registry()
    scenario.transport.reject_patches = True
    assert reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=old_registry) == [THREAD_ID]
    assert old_registry.marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {THREAD_ID: ROOT_ID}
    old_operation = old_registry.receipt_operation_keys_for_pr(REPOSITORY, PR_NUMBER)[THREAD_ID]
    scenario.transport.reject_patches = False
    scenario.transport.head = NEXT_HEAD
    other_registry = StaleReviewThreadRegistry(path=scenario.path / "other-process-rollback.json")
    second = scenario.close(claimed=claimed, registry=other_registry)
    assert second.resolved_thread_ids == (THREAD_ID,)

    def reject_cleanup_after_actual_unresolve():
        scenario.transport.reject_patches = True

    scenario.transport.before_unresolve = reject_cleanup_after_actual_unresolve
    assert reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, second.resolved_thread_ids, registry=other_registry) == [THREAD_ID]
    scenario.transport.before_unresolve = None
    scenario.transport.reject_patches = False
    newer_receipt = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert newer_receipt is not None
    assert newer_receipt.phase == "ROLLBACK_REQUIRED"
    assert newer_receipt.operation_key != old_operation
    assert scenario.transport.resolved is False
    effects_before = list(scenario.transport.effects)

    pending = retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=old_registry)

    assert pending == [THREAD_ID]
    assert scenario.transport.effects == effects_before
    assert observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt == newer_receipt
    assert old_registry.marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {}
    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=old_registry) == []
    assert scenario.transport.effects == effects_before + ["patch"]
    assert scenario.transport.effects.count("unresolve") == 2
    assert len(scenario.transport.posts) == 1


def test_reopened_operation_rearms_pending_guard_before_resolve(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())
    observed_pending = []

    def observe_pending():
        owned = [comment for comment in scenario.transport.comments if comment.login == CONTROLLER_LOGIN]
        assert len(owned) == 1
        assert "PENDING" in owned[0].body
        assert HEAD in owned[0].body
        observed_pending.append(owned[0].database_id)

    scenario.transport.before_resolve = observe_pending
    scenario.transport.move_head_after_resolve = True

    stale = scenario.close(claimed=claimed)

    assert observed_pending
    assert stale.resolved_thread_ids == ()
    assert scenario.transport.resolved is False
    assert scenario.transport.effects.count("unresolve") == 2
    assert len(scenario.transport.posts) == 1
    assert "ROLLED_BACK" in next(comment.body for comment in scenario.transport.comments if comment.login == CONTROLLER_LOGIN)


def test_pending_receipt_recovers_without_local_registry(receipt_scenario, monkeypatch):
    scenario = receipt_scenario
    registry = scenario.registry()

    def fail_registry(*_args, **_kwargs):
        raise OSError("Local state volume unavailable")

    monkeypatch.setattr(registry, "record_rollback_transition", fail_registry)
    scenario.transport.move_head_after_resolve = True
    with pytest.raises(StaleReviewThreadResolutionError):
        scenario.close(registry=registry)
    assert scenario.transport.resolved is True
    assert len(scenario.transport.posts) == 1

    fresh_registry = StaleReviewThreadRegistry(path=scenario.path / "fresh-empty-registry.json")
    pending = retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=fresh_registry)

    assert pending == []
    assert scenario.transport.resolved is False
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1


def test_resolved_pending_receipt_finishes_after_terminal_update_failure(receipt_scenario):
    scenario = receipt_scenario
    scenario.transport.reject_patches = True

    failed = scenario.close()

    assert failed.unfinished_outcomes
    assert scenario.transport.resolved is True
    owned = next(comment for comment in scenario.transport.comments if comment.login == CONTROLLER_LOGIN)
    assert "PENDING" in owned.body
    assert len(scenario.transport.posts) == 1
    assert scenario.transport.effects.count("resolve") == 1
    effects_before_recovery = list(scenario.transport.effects)
    scenario.transport.reject_patches = False

    fresh_registry = StaleReviewThreadRegistry(path=scenario.path / "fresh-terminal-update-registry.json")
    pending = retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=fresh_registry)

    assert pending == []
    assert scenario.transport.resolved is True
    assert "RESOLVED" in owned.body
    assert scenario.transport.effects == effects_before_recovery + ["patch"]
    assert len(scenario.transport.posts) == 1
    effects_after_recovery = list(scenario.transport.effects)
    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == []
    assert scenario.transport.effects == effects_after_recovery


@pytest.mark.parametrize("fault", ["fail_thread_reads", "missing_thread", "duplicate_thread", "missing_page_cursor"])
def test_unavailable_or_conflicting_observation_cannot_publish(receipt_scenario, fault):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    if fault == "missing_page_cursor":
        scenario.transport.page_size = 1
    setattr(scenario.transport, fault, True)

    result = scenario.close(claimed=claimed)

    assert result.resolved_thread_ids == ()
    assert result.unfinished_outcomes
    assert scenario.transport.posts == []
    assert scenario.transport.patches == []
    assert "resolve" not in scenario.transport.effects


def test_receipt_on_later_comment_page_is_reused(receipt_scenario):
    scenario = receipt_scenario
    for index in range(101):
        scenario.transport.append_comment(f"Discussion note {index}", login="human-reviewer", author_id=801)
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    assert first.resolved_thread_ids == (THREAD_ID,)
    assert any(offset >= 100 for offset in scenario.transport.page_reads)
    scenario.transport.page_reads.clear()

    replay = scenario.close(claimed=claimed)

    assert replay.resolved_thread_ids == (THREAD_ID,)
    assert any(offset >= 100 for offset in scenario.transport.page_reads)
    assert len(scenario.transport.posts) == 1


@pytest.mark.parametrize("status", ["STILL_VALID", "INCONCLUSIVE"])
def test_existing_receipt_does_not_authorize_new_substantive_review(receipt_scenario, status):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())
    scenario.transport.append_comment("The counter still survives the separate timeout retry; investigate that path.", login="auto-coder-reviewer[bot]", author_id=REVIEWER_ID)
    effects_before = list(scenario.transport.effects)

    result = scenario.close(status=status)

    assert result.resolved_thread_ids == ()
    assert result.unfinished_outcomes
    assert scenario.transport.resolved is False
    assert scenario.transport.effects == effects_before
    assert len(scenario.transport.posts) == 1


def test_changed_head_rebinds_same_reply_after_independent_acceptance(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())
    scenario.transport.head = NEXT_HEAD
    result = scenario.close(rationale="The independently inspected src/retry.py correction is valid on the new head.")

    assert result.resolved_thread_ids == (THREAD_ID,)
    assert len(scenario.transport.posts) == 1
    assert NEXT_HEAD in next(comment.body for comment in scenario.transport.comments if comment.login == CONTROLLER_LOGIN)


def test_new_head_independent_closure_retires_unresolved_prior_two_tier_receipt(receipt_scenario):
    scenario = receipt_scenario
    client = scenario.client()
    observation = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    old_receipt = ClosureReceipt(repository=REPOSITORY, pr_number=PR_NUMBER, thread_id=THREAD_ID, root_comment_database_id=ROOT_ID, operation_key="prior-two-tier-operation", validated_head_sha=HEAD, phase="PENDING", rationale="Previously validated", evidence="Prior evidence")
    put_receipt(client, observation, old_receipt)
    scenario.transport.head = NEXT_HEAD

    result = scenario.close(rationale="The independently inspected correction is valid on the new head.")

    assert result.resolved_thread_ids == (THREAD_ID,)
    assert scenario.transport.resolved
    assert len(scenario.transport.posts) == 1
    current = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert current is not None and current.phase == "RESOLVED" and current.validated_head_sha == NEXT_HEAD
    assert current.operation_key != old_receipt.operation_key


def test_wrong_author_receipt_cannot_be_adopted(receipt_scenario):
    scenario = receipt_scenario
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    owned_body = next(comment.body for comment in scenario.transport.comments if comment.login == CONTROLLER_LOGIN)
    scenario.transport.comments = _initial_comments()
    foreign = scenario.transport.append_comment(owned_body, login="implementation-agent[bot]", author_id=702)
    scenario.transport.resolved = False
    scenario.transport.posts.clear()
    scenario.transport.patches.clear()

    result = scenario.close()

    assert result.resolved_thread_ids == (THREAD_ID,)
    assert foreign.body == owned_body
    assert len(scenario.transport.posts) == 1
    assert all(comment_id != foreign.database_id for comment_id, _body in scenario.transport.patches)


@pytest.mark.parametrize("malformation", ["duplicate", "invalid_payload"])
def test_ambiguous_owned_receipt_does_not_create_replacement(receipt_scenario, malformation):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    assert scenario.close(claimed=claimed).resolved_thread_ids == (THREAD_ID,)
    owned = next(comment for comment in scenario.transport.comments if comment.login == CONTROLLER_LOGIN)
    if malformation == "duplicate":
        scenario.transport.append_comment(owned.body)
    else:
        owned.body = owned.body.splitlines()[0] + "\n<!-- broken JSON -->"
    effects_before = list(scenario.transport.effects)

    result = scenario.close(claimed=claimed)

    assert result.resolved_thread_ids == ()
    assert result.unfinished_outcomes
    assert scenario.transport.effects == effects_before
    assert len(scenario.transport.posts) == 1


def test_competing_publisher_observably_contends_and_later_reuses_reply(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    entered = Event()
    release = Event()

    def pause_before_first_create():
        entered.set()
        assert release.wait(5), "Test failed to release the actual reply transport"

    scenario.transport.before_create = pause_before_first_create
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(scenario.close, claimed=claimed)
        try:
            assert entered.wait(5), "Publisher did not reach the protected transport boundary"
            contending = scenario.close(claimed=claimed)
            assert contending.resolved_thread_ids == ()
            assert contending.unfinished_outcomes
            assert scenario.transport.posts == []
        finally:
            release.set()
        assert first.result(timeout=5).resolved_thread_ids == (THREAD_ID,)

    scenario.transport.before_create = None
    resumed = scenario.close(claimed=claimed)
    assert resumed.resolved_thread_ids == (THREAD_ID,)
    assert len(scenario.transport.posts) == 1


def test_publication_reopen_observably_contends_with_closure_lock(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    assert first.resolved_thread_ids == (THREAD_ID,)
    effects_before = list(scenario.transport.effects)
    entered = Event()
    release = Event()

    def hold_closure_lock():
        with closure_receipt_lock(REPOSITORY, PR_NUMBER):
            entered.set()
            assert release.wait(5), "Test failed to release the actual closure lock"

    with ThreadPoolExecutor(max_workers=1) as executor:
        lock_holder = executor.submit(hold_closure_lock)
        try:
            assert entered.wait(5), "Worker did not acquire the actual closure lock"
            reopened = reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())
            assert reopened == []
            assert scenario.transport.resolved is True
            assert scenario.transport.effects == effects_before
        finally:
            release.set()
        lock_holder.result(timeout=5)

    reopened = reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry())

    assert reopened == [THREAD_ID]
    assert scenario.transport.resolved is False
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1
    assert scenario.registry().rollback_transitions_for_pr(REPOSITORY, PR_NUMBER) == {}
    assert scenario.registry().marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {}


@pytest.mark.parametrize("guard", ["exact_operation", "wrong_key", "changed_rationale", "changed_head", "changed_operation", "resolved_prior"])
def test_historical_cleanup_only_retires_the_exact_pending_operation(receipt_scenario, guard):
    scenario = receipt_scenario
    scenario.transport.reject_patches = guard != "resolved_prior"
    scenario.close()
    scenario.transport.reject_patches = False
    client = scenario.client()
    observation = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    prior = observation.receipt
    assert prior is not None
    assert prior.phase == ("RESOLVED" if guard == "resolved_prior" else "PENDING")
    # The old operation was actually rolled back, then resolved independently.
    # Cleanup must preserve that newer resolved state.
    client.unresolve_review_thread(THREAD_ID)
    client.resolve_review_thread(THREAD_ID)
    desired = replace(prior, phase="ROLLED_BACK")
    confirmed_key = prior.operation_key
    if guard == "wrong_key":
        confirmed_key = "different-rollback-operation"
    elif guard == "changed_rationale":
        desired = replace(desired, rationale="A different rationale cannot inherit old rollback proof.")
    elif guard == "changed_head":
        desired = replace(desired, validated_head_sha=NEXT_HEAD)
    elif guard == "changed_operation":
        desired = replace(desired, operation_key="different-closure-operation")
    effects_before = list(scenario.transport.effects)
    owned = next(comment for comment in scenario.transport.comments if comment.login == CONTROLLER_LOGIN)
    body_before = owned.body

    with closure_receipt_lock(REPOSITORY, PR_NUMBER):
        if guard == "exact_operation":
            confirmed = put_receipt(client, observation, desired, confirmed_rollback_operation_key=confirmed_key)
            assert confirmed.receipt == desired
            assert scenario.transport.effects == effects_before + ["patch"]
            assert "ROLLED_BACK" in owned.body
        else:
            with pytest.raises(ClosureReceiptError):
                put_receipt(client, observation, desired, confirmed_rollback_operation_key=confirmed_key)
            assert scenario.transport.effects == effects_before
            assert owned.body == body_before

    assert scenario.transport.resolved is True
    assert len(scenario.transport.posts) == 1


def test_receipt_evidence_round_trips_markup_and_trailing_whitespace(receipt_scenario):
    scenario = receipt_scenario
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    client = scenario.client()
    observation = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    assert observation.receipt is not None
    desired = replace(observation.receipt, evidence="Boundary \u03b1 <retry> & --> remains verified.\n \t")
    effects_before = list(scenario.transport.effects)

    with closure_receipt_lock(REPOSITORY, PR_NUMBER):
        confirmed = put_receipt(client, observation, desired)

    assert confirmed.receipt == desired
    assert observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt == desired
    assert scenario.transport.effects == effects_before + ["patch"]
    assert len(scenario.transport.posts) == 1


@pytest.mark.parametrize("is_resolved", [True, False])
def test_required_rollback_cannot_be_promoted_or_rebound(receipt_scenario, is_resolved):
    scenario = receipt_scenario
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    client = scenario.client()
    observation = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    assert observation.receipt is not None
    with closure_receipt_lock(REPOSITORY, PR_NUMBER):
        observation = put_receipt(client, observation, replace(observation.receipt, phase="ROLLBACK_REQUIRED"))
    if not is_resolved:
        client.unresolve_review_thread(THREAD_ID)
        observation = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    obligation = observation.receipt
    assert obligation is not None
    effects_before = list(scenario.transport.effects)
    forbidden = (
        replace(obligation, phase="PENDING"),
        replace(obligation, phase="RESOLVED"),
        replace(obligation, validated_head_sha=NEXT_HEAD),
        replace(obligation, operation_key="another-closure-operation"),
        replace(obligation, rationale="A different rationale cannot replace the rollback obligation."),
        replace(obligation, phase="ROLLED_BACK", evidence="Changed evidence cannot inherit old rollback proof."),
    )

    with closure_receipt_lock(REPOSITORY, PR_NUMBER):
        for desired in forbidden:
            with pytest.raises(ClosureReceiptError):
                put_receipt(client, observation, desired, confirmed_rollback_operation_key=obligation.operation_key)
        assert put_receipt(client, observation, obligation).receipt == obligation

    assert scenario.transport.effects == effects_before
    assert scenario.transport.resolved is is_resolved
    assert len(scenario.transport.posts) == 1


@pytest.mark.parametrize("prior_state", ["missing", "rolled_back"])
def test_rollback_intent_cannot_manufacture_or_resurrect_an_operation(receipt_scenario, prior_state):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    first = scenario.close(claimed=claimed)
    assert first.resolved_thread_ids == (THREAD_ID,)
    client = scenario.client()
    prior = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert prior is not None
    if prior_state == "missing":
        scenario.transport.comments = _initial_comments()
        desired = replace(prior, phase="ROLLBACK_REQUIRED", comment_id=None)
    else:
        assert reopen_review_threads_after_publication_failure(client, REPOSITORY, PR_NUMBER, claimed, first.resolved_thread_ids, registry=scenario.registry()) == [THREAD_ID]
        client.resolve_review_thread(THREAD_ID)
        prior = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
        assert prior is not None and prior.phase == "ROLLED_BACK"
        desired = replace(prior, phase="ROLLBACK_REQUIRED")
    observation = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    effects_before = list(scenario.transport.effects)

    with closure_receipt_lock(REPOSITORY, PR_NUMBER), pytest.raises(ClosureReceiptError):
        put_receipt(client, observation, desired)

    assert scenario.transport.effects == effects_before
    assert scenario.transport.resolved is True
    assert len(scenario.transport.posts) == 1


def test_active_legacy_and_new_receipt_are_both_retired_after_rollback(receipt_scenario):
    scenario = receipt_scenario
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    scenario.transport.append_comment(f"{STALE_BLOCKER_MARKER}\n<!-- resolved-against-head: {HEAD} -->")
    scenario.transport.head = NEXT_HEAD

    pending = retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry())

    assert pending == []
    assert scenario.transport.resolved is False
    assert scenario.transport.effects.count("unresolve") == 1
    assert sum(body == STALE_BLOCKER_CLEARED_MARKER for body in scenario.transport.posts) == 1
    assert len(scenario.transport.posts) == 2
    effects_after_cleanup = list(scenario.transport.effects)

    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == []
    assert scenario.transport.effects == effects_after_cleanup


def _migrate_controller(scenario: ReceiptScenario, *, declare_history: bool = True, empty_history: bool = False) -> None:
    configuration = scenario.path / ".auto-coder" / "owner" / "repo" / "config.toml"
    configuration.parent.mkdir(parents=True, exist_ok=True)
    body = "[github-app-auto-coder-controller]\napp_id = 123\n"
    if declare_history:
        logins = "[]" if empty_history else f'["{CONTROLLER_LOGIN}"]'
        body += f"[github-controller-identity-history]\nprior_logins = {logins}\n"
    configuration.write_text(body, encoding="utf-8")
    scenario.transport.controller_login = "next-controller[bot]"
    scenario.transport.controller_account_id = 801


def test_prior_controller_pending_receipt_settles_original_reply_and_projection(receipt_scenario):
    scenario = receipt_scenario
    before_digest = scenario.claimed()[0].discussion_evidence_digest
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    original = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert original is not None
    remote = next(comment for comment in scenario.transport.comments if comment.database_id == original.comment_id)
    remote.body = format_receipt(replace(original, phase="PENDING"))
    _migrate_controller(scenario)
    effects_before = list(scenario.transport.effects)

    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == []

    observed = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    assert observed.receipt == original
    assert observed.publisher_login == CONTROLLER_LOGIN
    assert observed.publisher_account_id == 701
    assert observed.author_set is not None
    assert substantive_discussion_digest(observed.thread, observed.author_set) == before_digest
    assert scenario.transport.effects == effects_before + ["patch"]
    assert len(scenario.transport.posts) == 1
    assert remote.login == CONTROLLER_LOGIN and remote.author_id == 701


def test_prior_controller_receipt_permission_denial_retains_exact_pending_operation(receipt_scenario):
    scenario = receipt_scenario
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    original = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert original is not None
    pending = replace(original, phase="ROLLBACK_REQUIRED")
    remote = next(comment for comment in scenario.transport.comments if comment.database_id == original.comment_id)
    remote.body = format_receipt(pending)
    _migrate_controller(scenario)
    scenario.transport.reject_patches = True

    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == [THREAD_ID]
    assert observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt == pending
    assert len(scenario.transport.posts) == 1
    assert scenario.transport.effects.count("unresolve") == 1
    assert scenario.registry().marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {THREAD_ID: ROOT_ID}

    scenario.transport.reject_patches = False
    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == []
    recovered = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    assert recovered.receipt == replace(original, phase="ROLLED_BACK")
    assert recovered.publisher_account_id == 701
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1


@pytest.mark.parametrize("phase", ["PENDING", "RESOLVED", "ROLLED_BACK"])
@pytest.mark.parametrize("changed_field", ["operation_key", "validated_head_sha"])
def test_historical_reply_cannot_be_rebound_even_with_edit_permission(receipt_scenario, phase, changed_field):
    scenario = receipt_scenario
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    original = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert original is not None
    original = replace(original, phase=phase)
    remote = next(comment for comment in scenario.transport.comments if comment.database_id == original.comment_id)
    remote.body = format_receipt(original)
    scenario.transport.resolved = phase == "RESOLVED"
    _migrate_controller(scenario)
    client = scenario.client()
    observed = observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    effects_before = list(scenario.transport.effects)
    desired = replace(original, **{changed_field: NEXT_HEAD if changed_field == "validated_head_sha" else "different-operation"})

    with closure_receipt_lock(REPOSITORY, PR_NUMBER), pytest.raises(ClosureReceiptError, match="historical controller receipt cannot be rebound"):
        put_receipt(client, observed, desired)

    assert observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt == original
    assert scenario.transport.effects == effects_before
    assert len(scenario.transport.posts) == 1


@pytest.mark.parametrize("candidate", ["relevant", "different-repository", "different-pr", "different-thread", "quoted", "malformed"])
def test_unknown_history_blocks_only_exact_relevant_receipt_candidates(receipt_scenario, candidate):
    scenario = receipt_scenario
    historical = ClosureReceipt(repository=REPOSITORY, pr_number=PR_NUMBER, thread_id=THREAD_ID, root_comment_database_id=ROOT_ID, operation_key="old-operation", validated_head_sha=HEAD)
    if candidate == "different-repository":
        historical = replace(historical, repository="owner/other")
    elif candidate == "different-pr":
        historical = replace(historical, pr_number=PR_NUMBER + 1)
    elif candidate == "different-thread":
        historical = replace(historical, thread_id="another-thread")
    body = format_receipt(historical)
    if candidate == "quoted":
        body = "A review discusses this example:\n" + body
    elif candidate == "malformed":
        body = body.splitlines()[0] + "\nThis ordinary message has no receipt envelope."
    scenario.transport.append_comment(body)
    _migrate_controller(scenario, declare_history=False)
    client = scenario.client()

    if candidate == "relevant":
        with pytest.raises(ClosureReceiptError, match="historical closure receipt authorship"):
            observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    else:
        assert observe_closure_receipt(client, REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt is None
    assert scenario.transport.posts == []
    assert scenario.transport.patches == []
    assert scenario.transport.effects == []


def test_current_and_prior_owned_receipts_remain_ambiguous(receipt_scenario):
    scenario = receipt_scenario
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    original = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert original is not None
    _migrate_controller(scenario)
    scenario.transport.append_comment(format_receipt(original), login=scenario.transport.controller_login, author_id=scenario.transport.controller_account_id)
    effects_before = list(scenario.transport.effects)

    with pytest.raises(ClosureReceiptError, match="Multiple owned closure receipts"):
        observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)

    assert scenario.transport.effects == effects_before
    assert len(scenario.transport.posts) == 1


def test_prior_controller_stale_blocker_is_reconciled_and_cleared_by_active_controller(receipt_scenario):
    scenario = receipt_scenario
    scenario.transport.resolved = True
    historical = scenario.transport.append_comment(f"{STALE_BLOCKER_MARKER}\n<!-- resolved-against-head: {HEAD} -->")
    original_body = historical.body
    scenario.transport.head = NEXT_HEAD
    _migrate_controller(scenario)
    client = scenario.client()

    pending, incomplete, _threads = _find_github_stale_blockers(client, REPOSITORY, PR_NUMBER)
    assert pending == {THREAD_ID: ROOT_ID} and incomplete == []
    assert retry_pending_stale_review_thread_rollbacks(client, REPOSITORY, PR_NUMBER, registry=scenario.registry()) == []

    assert historical.body == original_body and historical.author_id == 701
    cleared = [comment for comment in scenario.transport.comments if comment.body == STALE_BLOCKER_CLEARED_MARKER]
    assert len(cleared) == 1
    assert cleared[0].author_id == 801
    assert scenario.transport.effects == ["unresolve", "reply"]
    assert _find_github_stale_blockers(client, REPOSITORY, PR_NUMBER)[:2] == ({}, [])


def test_fresh_app_without_history_can_close_when_no_historical_candidate_exists(receipt_scenario):
    scenario = receipt_scenario
    _migrate_controller(scenario, declare_history=False)

    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    observed = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    assert observed.publisher_account_id == 801
    assert len(scenario.transport.posts) == 1


def test_complete_empty_history_keeps_copied_receipt_as_discussion(receipt_scenario):
    scenario = receipt_scenario
    historical = ClosureReceipt(repository=REPOSITORY, pr_number=PR_NUMBER, thread_id=THREAD_ID, root_comment_database_id=ROOT_ID, operation_key="copied-operation", validated_head_sha=HEAD)
    copied = scenario.transport.append_comment(format_receipt(historical))
    original_body = copied.body
    _migrate_controller(scenario, empty_history=True)

    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    assert copied.body == original_body
    assert len(scenario.transport.posts) == 1
    assert all(comment_id != copied.database_id for comment_id, _body in scenario.transport.patches)


@pytest.mark.parametrize("namespace", ["repository", "api_origin"])
def test_semantic_projection_rejects_wrong_namespace_attributed_receipt(receipt_scenario, namespace):
    scenario = receipt_scenario
    historical = ClosureReceipt(repository=REPOSITORY, pr_number=PR_NUMBER, thread_id=THREAD_ID, root_comment_database_id=ROOT_ID, operation_key="historical-operation", validated_head_sha=HEAD)
    historical = replace(historical, **{namespace: "owner/other" if namespace == "repository" else "https://github.example"})
    scenario.transport.append_comment(format_receipt(historical))
    _migrate_controller(scenario)
    client = scenario.client()
    thread = client.get_pr_review_threads_strict(REPOSITORY, PR_NUMBER)[0]

    with pytest.raises(ClosureReceiptError, match="different API/repository/PR namespace"):
        substantive_discussion_digest(thread, controller_author_set_for_client(client, REPOSITORY))

    assert scenario.transport.effects == []


def test_prior_controller_association_does_not_grant_review_root_authority(receipt_scenario):
    scenario = receipt_scenario
    scenario.transport.comments[0].login = CONTROLLER_LOGIN
    scenario.transport.comments[0].author_id = 701
    _migrate_controller(scenario)
    client = scenario.client()

    classified = classify_review_threads(client.get_pr_review_threads_strict(REPOSITORY, PR_NUMBER), {REVIEWER_ID}, authenticated_controller_login=controller_author_set_for_client(client, REPOSITORY))

    assert classified.claimed == ()
    assert classified.blocking_unresolved_count == 1
    assert scenario.transport.effects == []


def test_unavailable_identity_before_publication_rollback_retains_obligation(receipt_scenario):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    assert scenario.close(claimed=claimed).resolved_thread_ids == (THREAD_ID,)
    before = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    effects_before = list(scenario.transport.effects)
    scenario.transport.controller_account_id = 0

    assert reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, (THREAD_ID,), registry=scenario.registry()) == []
    assert scenario.registry().rollback_transitions_for_pr(REPOSITORY, PR_NUMBER) == {THREAD_ID: ROOT_ID}
    assert scenario.transport.effects == effects_before

    scenario.transport.controller_account_id = 701
    assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == []
    observed = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID)
    assert before is not None
    assert observed.receipt == replace(before, phase="ROLLED_BACK")
    assert scenario.transport.effects.count("unresolve") == 1
    assert len(scenario.transport.posts) == 1


@pytest.fixture
def refusal_recovery(receipt_scenario, monkeypatch):
    """Drive the real PR stale gate, native adapter and reopened JSON registry."""
    scenario = receipt_scenario
    assert scenario.close().resolved_thread_ids == (THREAD_ID,)
    scenario.transport.head = NEXT_HEAD
    scenario.transport.append_comment(f"{STALE_BLOCKER_MARKER}\n<!-- resolved-against-head: {HEAD} -->")
    stages, next_checks = [], []
    pr = {"number": PR_NUMBER, "state": "open", "head": {"sha": NEXT_HEAD, "ref": "feature"}, "base": {"sha": BASE, "ref": "main"}}
    monkeypatch.setenv("AUTO_CODER_PR_REVIEW_THREAD_GATE", "true")
    monkeypatch.setattr(processor, "_reject_unsafe_codex_cloud_pr", lambda *_: processor.UnsafeCodexCloudPRResult(authoritative_pr_data=pr))
    monkeypatch.setattr(processor, "_record_pr_stage", lambda *args: stages.append(args))
    monkeypatch.setattr(processor, "_apply_review_adjudication_effects", lambda *_: (processor.PRActionList(), False))
    monkeypatch.setattr(processor, "_merge_pr", lambda *_args, **_kwargs: pytest.fail("Stale rollback cannot authorize merge"))

    def next_check(**_kwargs):
        next_checks.append("ordinary-ci-check")
        raise RuntimeError("Controlled stop after stale gate")

    monkeypatch.setattr(processor, "check_github_actions_and_exit_if_in_progress", next_check)
    mode = {"errors": [{"type": "FORBIDDEN", "path": ["unresolveReviewThread"], "message": "Resource not accessible by integration"}]}
    base_request = scenario.transport.caching_request

    def request(client, method, url, **kwargs):
        if "unresolveReviewThread" in kwargs["json"]["query"] and mode["errors"] is not None:
            scenario.transport.unresolve_attempts += 1
            return scenario.transport._response(url, {"data": {"unresolveReviewThread": None}, "errors": mode["errors"]})
        return base_request(client, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)

    def invoke():
        # Both the controller client and the actual durable store reopen on
        # every invocation; no in-memory suppression can satisfy this oracle.
        return processor._handle_pr_merge(scenario.client(), REPOSITORY, pr, AutomationConfig(), {})

    return scenario, mode, pr, stages, next_checks, invoke


def _reopened_refusals(scenario):
    return StaleReviewThreadRegistry(scenario.path / ".auto-coder" / "stale_review_threads.json").refusals_for_pr(REPOSITORY, PR_NUMBER)


def test_pr_refusal_survives_restart_and_new_head_then_native_settlement(refusal_recovery):
    scenario, _mode, pr, stages, next_checks, invoke = refusal_recovery
    for head in [NEXT_HEAD, NEXT_HEAD, "4" * 40]:
        pr["head"]["sha"] = scenario.transport.head = head
        actions = invoke()
        assert any("authorization refused" in action for action in actions)
        assert next_checks == []
        assert stages[-1][3].value == "blocked"
        assert stages[-1][4]["authorization_refused_thread_ids"] == [THREAD_ID]
        refusal = _reopened_refusals(scenario)[THREAD_ID]
        assert refusal.state == "authorization_refused"
        assert refusal.root_comment_database_id == ROOT_ID
        assert refusal.receipt_operation_key
        assert refusal.refused_sender
        assert scenario.transport.unresolve_attempts == 1
        assert scenario.transport.resolved is True

    scenario.transport.resolved = False
    scenario.transport.reject_patches = True
    invoke()
    assert next_checks == []
    registry = StaleReviewThreadRegistry(scenario.path / ".auto-coder" / "stale_review_threads.json")
    assert registry.marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {THREAD_ID: ROOT_ID}
    scenario.transport.reject_patches = False
    invoke()
    assert next_checks == ["ordinary-ci-check"]
    assert scenario.transport.unresolve_attempts == 1
    assert registry._records_for_pr(REPOSITORY, PR_NUMBER) == []
    receipt = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert receipt is not None and receipt.phase == "ROLLED_BACK"
    assert scenario.transport.posts.count(STALE_BLOCKER_CLEARED_MARKER) == 1


@pytest.mark.parametrize("failure", ["unreadable", "incomplete", "missing", "unverified-sender"])
def test_pr_refusal_unknown_readback_stays_blocked(refusal_recovery, failure):
    scenario, _mode, _pr, stages, next_checks, invoke = refusal_recovery
    invoke()
    if failure == "unreadable":
        scenario.transport.fail_thread_reads = True
    elif failure == "incomplete":
        scenario.transport.page_size = 1
        scenario.transport.missing_page_cursor = True
    elif failure == "missing":
        scenario.transport.missing_thread = True
    else:
        scenario.transport.controller_account_id = 0
    invoke()
    assert next_checks == []
    assert scenario.transport.unresolve_attempts == 1
    assert _reopened_refusals(scenario)[THREAD_ID].state == "authorization_refused"
    assert stages[-1][3].value in {"failed", "blocked"}


@pytest.mark.parametrize("allowed", [False, True])
def test_pr_verified_sender_change_permits_one_new_attempt(refusal_recovery, allowed):
    scenario, mode, _pr, _stages, next_checks, invoke = refusal_recovery
    invoke()
    _migrate_controller(scenario)
    if allowed:
        mode["errors"] = None
    invoke()
    invoke()
    assert scenario.transport.unresolve_attempts == 2
    if allowed:
        assert next_checks == ["ordinary-ci-check", "ordinary-ci-check"]
        assert _reopened_refusals(scenario) == {}
        receipt = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
        assert receipt is not None and receipt.phase == "ROLLED_BACK"
    else:
        assert next_checks == []
        assert _reopened_refusals(scenario)[THREAD_ID].state == "authorization_refused"


@pytest.mark.parametrize(
    "errors",
    [
        [{"message": "Resource not accessible by integration"}],
        [{"type": "FORBIDDEN", "path": ["resolveReviewThread"]}],
        [{"type": "RATE_LIMITED", "path": ["unresolveReviewThread"]}],
        [{"type": "FORBIDDEN", "path": ["unresolveReviewThread"]}, {"type": "INTERNAL", "path": ["unresolveReviewThread"]}],
    ],
)
def test_pr_nondefinitive_errors_remain_retryable(refusal_recovery, errors):
    scenario, mode, _pr, _stages, next_checks, invoke = refusal_recovery
    mode["errors"] = errors
    invoke()
    invoke()
    assert scenario.transport.unresolve_attempts == 2
    assert _reopened_refusals(scenario) == {}
    assert next_checks == []
    mode["errors"] = None
    invoke()
    assert scenario.transport.unresolve_attempts == 3
    assert next_checks == ["ordinary-ci-check"]


def test_pr_denial_does_not_suppress_another_threads_allowed_rollback(refusal_recovery, monkeypatch):
    scenario, _mode, _pr, _stages, next_checks, invoke = refusal_recovery
    other_id, other_root = "PRRT_independent", 911
    other_comments = [RemoteComment(other_root, "Independent review", "auto-coder-reviewer[bot]", REVIEWER_ID, None), RemoteComment(other_root + 1, STALE_BLOCKER_MARKER, reply_to=other_root)]
    resolved, attempts = True, 0
    previous_request = gh_cache._caching_request
    previous_reply = scenario.transport.create_reply_for_review_comment

    def request(client, method, url, **kwargs):
        nonlocal resolved, attempts
        payload = kwargs["json"]
        if "unresolveReviewThread" in payload["query"] and payload["variables"]["threadId"] == other_id:
            attempts += 1
            resolved = False
            return scenario.transport._response(url, {"data": {"unresolveReviewThread": {"thread": {"id": other_id, "isResolved": False}}}})
        response = previous_request(client, method, url, **kwargs)
        data = response.json()
        if "repository" in (data.get("data") or {}):
            data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"].append({"id": other_id, "isResolved": resolved, "isOutdated": False, "comments": {"nodes": [item.graphql_node() for item in other_comments], "pageInfo": {"hasNextPage": False, "endCursor": None}}})
            return scenario.transport._response(url, data)
        return response

    def reply(owner, repo, number, root, *, body):
        if root != other_root:
            return previous_reply(owner, repo, number, root, body=body)
        assert (owner, repo, number, body) == ("owner", "repo", PR_NUMBER, STALE_BLOCKER_CLEARED_MARKER)
        comment = RemoteComment(other_root + len(other_comments), body, reply_to=other_root)
        other_comments.append(comment)
        return {"id": comment.database_id, "body": body}

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    monkeypatch.setattr(scenario.transport, "create_reply_for_review_comment", reply)
    invoke()
    invoke()
    assert scenario.transport.unresolve_attempts == 1
    assert attempts == 1
    assert resolved is False
    assert other_comments[-1].body == STALE_BLOCKER_CLEARED_MARKER
    assert next_checks == []
    registry = StaleReviewThreadRegistry(scenario.path / ".auto-coder" / "stale_review_threads.json")
    assert registry.pending_for_pr(REPOSITORY, PR_NUMBER) == [THREAD_ID]
    assert registry.marker_cleanup_pending_for_pr(REPOSITORY, PR_NUMBER) == {}


@pytest.mark.parametrize("outcome", ["refused", "uncertain", "uncertain-applied"])
def test_initial_stale_resolve_refusal_sends_only_once(receipt_scenario, monkeypatch, outcome):
    scenario = receipt_scenario
    scenario.transport.move_head_after_resolve = True
    previous_request = scenario.transport.caching_request
    reads_at_last_send = -1

    def request(client, method, url, **kwargs):
        nonlocal reads_at_last_send
        if "unresolveReviewThread" in kwargs["json"]["query"]:
            assert len(scenario.transport.page_reads) > reads_at_last_send
            reads_at_last_send = len(scenario.transport.page_reads)
            scenario.transport.unresolve_attempts += 1
            if outcome == "uncertain-applied":
                scenario.transport.resolved = False
            if outcome.startswith("uncertain"):
                raise httpx.ReadTimeout("Controlled ambiguous initial rollback")
            return scenario.transport._response(url, {"data": {"unresolveReviewThread": None}, "errors": [{"type": "FORBIDDEN", "path": ["unresolveReviewThread"]}]})
        return previous_request(client, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    with pytest.raises(StaleReviewThreadResolutionError):
        scenario.close()
    assert scenario.transport.unresolve_attempts == 1
    if outcome == "refused":
        assert scenario.registry().refusals_for_pr(REPOSITORY, PR_NUMBER)[THREAD_ID].receipt_operation_key
    else:
        assert scenario.registry().rollback_transitions_for_pr(REPOSITORY, PR_NUMBER) == {THREAD_ID: ROOT_ID}
    pending = retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry())
    assert pending == ([] if outcome == "uncertain-applied" else [THREAD_ID])
    assert scenario.transport.unresolve_attempts == (2 if outcome == "uncertain" else 1)
    if outcome == "uncertain-applied":
        assert scenario.registry()._records_for_pr(REPOSITORY, PR_NUMBER) == []
        receipt = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
        assert receipt is not None and receipt.phase == "ROLLED_BACK"


@pytest.mark.parametrize("response_kind", ["http-forbidden", "cached-forbidden", "transport", "unconfirmed"])
def test_pr_ambiguous_or_unverified_refusal_needs_readback_before_retry(refusal_recovery, monkeypatch, response_kind):
    scenario, mode, _pr, _stages, next_checks, invoke = refusal_recovery
    previous_request = gh_cache._caching_request

    def request(client, method, url, **kwargs):
        if "unresolveReviewThread" not in kwargs["json"]["query"]:
            return previous_request(client, method, url, **kwargs)
        scenario.transport.unresolve_attempts += 1
        if response_kind == "transport":
            raise httpx.ReadTimeout("Controlled ambiguous send")
        response = scenario.transport._response(url, {"data": {"unresolveReviewThread": None}, "errors": mode["errors"]})
        if response_kind == "http-forbidden":
            return httpx.Response(403, json=response.json(), request=response.request)
        if response_kind == "cached-forbidden":
            response.from_cache = True
            return response
        return scenario.transport._response(url, {"data": {}})

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    invoke()
    assert scenario.transport.unresolve_attempts == 1
    assert _reopened_refusals(scenario) == {}
    scenario.transport.fail_thread_reads = True
    invoke()
    assert scenario.transport.unresolve_attempts == 1
    assert next_checks == []
    scenario.transport.fail_thread_reads = False
    invoke()
    assert scenario.transport.unresolve_attempts == 2
    assert _reopened_refusals(scenario) == {}
    assert next_checks == []


def test_unrelated_graphql_refusal_preserves_value_error_interface(receipt_scenario, monkeypatch):
    scenario = receipt_scenario

    def request(_client, _method, url, **_kwargs):
        return scenario.transport._response(url, {"data": None, "errors": [{"type": "FORBIDDEN", "path": ["updateIssue"], "message": "Controlled denial"}]})

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    with pytest.raises(ValueError, match="GraphQL query failed: Controlled denial") as caught:
        scenario.client().graphql_query("mutation { updateIssue { id } }")
    assert type(caught.value) is ValueError
    assert scenario.transport.unresolve_attempts == 0


def test_ordinary_resolve_refusal_is_retained_and_settles_from_readback(receipt_scenario, monkeypatch):
    """#3129 REQ-001..003: exact refusal survives reconstruction without a resend."""
    scenario = receipt_scenario
    attempts = []
    previous_request = scenario.transport.caching_request

    def request(client, method, url, **kwargs):
        if "resolveReviewThread" in kwargs["json"]["query"] and "unresolveReviewThread" not in kwargs["json"]["query"]:
            attempts.append(kwargs["json"]["variables"]["threadId"])
            return scenario.transport._response(
                url,
                {
                    "data": {"resolveReviewThread": None},
                    "errors": [{"type": "FORBIDDEN", "path": ["resolveReviewThread"], "message": "Controlled denial"}],
                },
            )
        return previous_request(client, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    first = scenario.close()
    second = scenario.close(registry=StaleReviewThreadRegistry(path=scenario.path / "rollback.json"))

    assert attempts == [THREAD_ID]
    assert first.resolved_thread_ids == second.resolved_thread_ids == ()
    assert first.unresolved_thread_ids == second.unresolved_thread_ids == (THREAD_ID,)
    assert any("authorization refusal remains active" in error for error in second.errors)
    assert scenario.transport.resolved is False

    scenario.transport.head = NEXT_HEAD
    advanced = scenario.close(registry=StaleReviewThreadRegistry(path=scenario.path / "rollback.json"))
    assert advanced.unresolved_thread_ids == (THREAD_ID,)
    assert attempts == [THREAD_ID]

    # Native exact-thread readback, not the old failed response, settles the
    # existing pending receipt without another outbound resolve mutation.
    claimed = scenario.claimed()
    scenario.transport.resolved = True
    settled = scenario.close(claimed=claimed, registry=StaleReviewThreadRegistry(path=scenario.path / "rollback.json"))
    assert settled.resolved_thread_ids == (THREAD_ID,)
    assert attempts == [THREAD_ID]
    assert StaleReviewThreadRegistry(path=scenario.path / "rollback.json").resolution_refusals_for_pr(REPOSITORY, PR_NUMBER) == {}


def test_pr_processing_preserves_resolve_refusal_across_head_and_native_settlement(receipt_scenario, monkeypatch):
    """#3129 REQ-002..003: startup recovery cannot consume an ordinary refusal."""
    scenario = receipt_scenario
    registry_path = scenario.path / ".auto-coder" / "stale_review_threads.json"
    resolves, unresolves, merges = [], [], []
    previous_request = scenario.transport.caching_request
    deny = True

    def request(client, method, url, **kwargs):
        query = kwargs["json"]["query"]
        if "unresolveReviewThread" in query:
            unresolves.append(kwargs["json"]["variables"]["threadId"])
        if "resolveReviewThread" in query and "unresolveReviewThread" not in query:
            resolves.append(kwargs["json"]["variables"]["threadId"])
            if deny:
                return scenario.transport._response(
                    url,
                    {"data": {"resolveReviewThread": None}, "errors": [{"type": "FORBIDDEN", "path": ["resolveReviewThread"]}]},
                )
        return previous_request(client, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    monkeypatch.setenv("HOME", str(scenario.path))
    assert scenario.close(registry=StaleReviewThreadRegistry(registry_path)).unresolved_thread_ids == (THREAD_ID,)
    assert resolves == [THREAD_ID]

    pr = {"number": PR_NUMBER, "state": "open", "head": {"sha": NEXT_HEAD, "ref": "feature"}, "base": {"sha": BASE, "ref": "main"}}
    scenario.transport.head = NEXT_HEAD
    claimed = scenario.claimed()
    scenario.transport.resolved = True
    monkeypatch.setenv("AUTO_CODER_PR_REVIEW_THREAD_GATE", "true")
    monkeypatch.setattr(processor, "_reject_unsafe_codex_cloud_pr", lambda *_: processor.UnsafeCodexCloudPRResult(authoritative_pr_data=pr))
    monkeypatch.setattr(processor, "_record_pr_stage", lambda *_: None)
    monkeypatch.setattr(processor, "_apply_review_adjudication_effects", lambda *_: (processor.PRActionList(), False))
    monkeypatch.setattr(processor, "_merge_pr", lambda *_args, **_kwargs: merges.append(PR_NUMBER))
    monkeypatch.setattr(
        processor,
        "check_github_actions_and_exit_if_in_progress",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("controlled stop after startup recovery")),
    )

    actions = processor._handle_pr_merge(scenario.client(), REPOSITORY, pr, AutomationConfig(), {})
    assert actions == [f"Error handling PR merge for PR #{PR_NUMBER}: controlled stop after startup recovery"]
    reopened = StaleReviewThreadRegistry(registry_path)
    assert reopened.resolution_refusals_for_pr(REPOSITORY, PR_NUMBER)[THREAD_ID].state == "resolution_authorization_refused"
    assert unresolves == []
    assert resolves == [THREAD_ID]
    assert merges == []

    # The subsequent accepted ordinary closure uses exact native readback and
    # current-head/discussion checks to settle, without either mutation.
    settled = scenario.close(claimed=claimed, registry=StaleReviewThreadRegistry(registry_path))
    assert settled.resolved_thread_ids == (THREAD_ID,)
    assert resolves == [THREAD_ID]
    assert unresolves == []
    assert merges == []
    assert reopened.resolution_refusals_for_pr(REPOSITORY, PR_NUMBER) == {}


@pytest.mark.parametrize(
    "response",
    [
        {"data": {"resolveReviewThread": None}, "errors": [{"message": "Resource not accessible by integration"}]},
        {"data": {"resolveReviewThread": None}, "errors": [{"type": "FORBIDDEN", "path": ["resolveReviewThread"]}, {"type": "INTERNAL", "path": ["resolveReviewThread"]}]},
        {"data": {"resolveReviewThread": None}, "errors": [{"type": "FORBIDDEN", "path": ["unresolveReviewThread"]}]},
        {"data": {"resolveReviewThread": None}, "errors": [{"type": "FORBIDDEN", "path": ["resolveReviewThread", "thread"]}]},
        {"data": {"resolveReviewThread": {"thread": {"id": THREAD_ID, "isResolved": True}}}, "errors": [{"type": "FORBIDDEN", "path": ["resolveReviewThread"]}]},
        {"data": {"resolveReviewThread": None}, "errors": [{"type": "INTERNAL", "path": ["resolveReviewThread"], "message": "FORBIDDEN: Resource not accessible by integration"}]},
    ],
)
def test_ordinary_resolve_uncertain_response_is_not_retained(receipt_scenario, monkeypatch, response):
    """#3129 REQ-001/REQ-003: flattened or mixed errors remain ordinary failures."""
    scenario = receipt_scenario
    attempts = []
    previous_request = scenario.transport.caching_request

    def request(client, method, url, **kwargs):
        if "resolveReviewThread" in kwargs["json"]["query"] and "unresolveReviewThread" not in kwargs["json"]["query"]:
            attempts.append(kwargs["json"]["variables"]["threadId"])
            return scenario.transport._response(url, response)
        return previous_request(client, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    scenario.close()
    scenario.close(registry=StaleReviewThreadRegistry(path=scenario.path / "rollback.json"))
    assert attempts == [THREAD_ID, THREAD_ID]
    assert StaleReviewThreadRegistry(path=scenario.path / "rollback.json").resolution_refusals_for_pr(REPOSITORY, PR_NUMBER) == {}


@pytest.mark.parametrize("response_kind", ["cached", "http-error"])
def test_ordinary_resolve_requires_fresh_successful_http_refusal(receipt_scenario, monkeypatch, response_kind):
    """#3129 REQ-001: structured fields alone cannot establish freshness."""
    scenario = receipt_scenario
    attempts = []
    previous_request = scenario.transport.caching_request

    def request(client, method, url, **kwargs):
        query = kwargs["json"]["query"]
        if "resolveReviewThread" in query and "unresolveReviewThread" not in query:
            attempts.append(kwargs["json"]["variables"]["threadId"])
            response = httpx.Response(
                200 if response_kind == "cached" else 403,
                json={"data": {"resolveReviewThread": None}, "errors": [{"type": "FORBIDDEN", "path": ["resolveReviewThread"]}]},
                request=httpx.Request("POST", url),
            )
            response.from_cache = response_kind == "cached"
            return response
        return previous_request(client, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    for _ in range(2):
        result = scenario.close(registry=StaleReviewThreadRegistry(path=scenario.path / "rollback.json"))
        assert result.unresolved_thread_ids == (THREAD_ID,)
    assert attempts == [THREAD_ID, THREAD_ID]
    assert scenario.registry().resolution_refusals_for_pr(REPOSITORY, PR_NUMBER) == {}


def test_pr_refusal_cannot_settle_a_different_rollback_identity(refusal_recovery):
    scenario, _mode, _pr, _stages, next_checks, invoke = refusal_recovery
    invoke()
    original = observe_closure_receipt(scenario.client(), REPOSITORY, PR_NUMBER, THREAD_ID, ROOT_ID).receipt
    assert original is not None
    remote = next(item for item in scenario.transport.comments if item.database_id == original.comment_id)
    # Only the synthetic native response changes; the durable refusal store
    # remains owned by the production consumer throughout this regression.
    remote.body = format_receipt(replace(original, operation_key="different-operation"))
    scenario.transport.resolved = False
    invoke()
    assert next_checks == []
    assert scenario.transport.unresolve_attempts == 1
    assert _reopened_refusals(scenario)[THREAD_ID].receipt_operation_key == original.operation_key
    assert remote.body == format_receipt(replace(original, operation_key="different-operation"))
    remote.body = format_receipt(original)
    invoke()
    assert next_checks == ["ordinary-ci-check"]
    assert scenario.transport.unresolve_attempts == 1
    assert _reopened_refusals(scenario) == {}


def test_unrelated_graphql_keeps_transport_retry_policy(receipt_scenario, monkeypatch):
    attempts = []

    def request(_client, _method, url, **_kwargs):
        attempts.append(url)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("Controlled unrelated transport failure")
        return receipt_scenario.transport._response(url, {"data": {"viewer": {"login": "controlled"}}})

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    assert receipt_scenario.client().graphql_query("query { viewer { login } }") == {"data": {"viewer": {"login": "controlled"}}}
    assert len(attempts) == 2


@pytest.mark.parametrize("failure_count", [1, 4])
def test_non_stale_unresolve_keeps_production_adapter_transport_retries(receipt_scenario, monkeypatch, failure_count):
    scenario = receipt_scenario
    scenario.transport.resolved = True
    requests = []
    previous_request = scenario.transport.caching_request

    def request(client, method, url, **kwargs):
        if "unresolveReviewThread" in kwargs["json"]["query"]:
            requests.append(kwargs["json"]["variables"]["threadId"])
            if len(requests) <= failure_count:
                raise httpx.ReadTimeout("Controlled ordinary reopen transport failure")
        return previous_request(client, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    if failure_count == 4:
        with pytest.raises(httpx.ReadTimeout, match="Controlled ordinary reopen transport failure"):
            scenario.client().unresolve_review_thread(THREAD_ID)
        assert requests == [THREAD_ID] * 4
        assert scenario.transport.resolved is True
    else:
        scenario.client().unresolve_review_thread(THREAD_ID)
        assert requests == [THREAD_ID] * 2
        assert scenario.transport.resolved is False
    assert scenario.registry()._records_for_pr(REPOSITORY, PR_NUMBER) == []


def test_non_stale_unresolve_keeps_production_adapter_graphql_error(receipt_scenario, monkeypatch):
    scenario = receipt_scenario
    requests = []

    def request(_client, _method, url, **kwargs):
        requests.append(kwargs["json"]["variables"]["threadId"])
        return scenario.transport._response(url, {"data": {"unresolveReviewThread": None}, "errors": [{"type": "FORBIDDEN", "path": ["unresolveReviewThread"], "message": "Controlled ordinary reopen denial"}]})

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    with pytest.raises(ValueError, match="GraphQL query failed: Controlled ordinary reopen denial") as caught:
        scenario.client().unresolve_review_thread(THREAD_ID)
    assert type(caught.value) is ValueError
    assert requests == [THREAD_ID]
    assert scenario.registry()._records_for_pr(REPOSITORY, PR_NUMBER) == []


def test_publication_rollback_keeps_prior_errors_then_hands_off_to_stale_recovery(receipt_scenario, monkeypatch):
    scenario = receipt_scenario
    claimed = scenario.claimed()
    assert scenario.close(claimed=claimed).resolved_thread_ids == (THREAD_ID,)
    previous_request = scenario.transport.caching_request

    def request(client, method, url, **kwargs):
        if "unresolveReviewThread" in kwargs["json"]["query"]:
            scenario.transport.unresolve_attempts += 1
            return scenario.transport._response(url, {"data": {"unresolveReviewThread": None}, "errors": [{"type": "FORBIDDEN", "path": ["unresolveReviewThread"], "message": "Controlled publication rollback denial"}]})
        return previous_request(client, method, url, **kwargs)

    monkeypatch.setattr(gh_cache, "_caching_request", request)
    assert reopen_review_threads_after_publication_failure(scenario.client(), REPOSITORY, PR_NUMBER, claimed, [THREAD_ID], registry=scenario.registry()) == []
    # This caller does not opt in: retain its original three-attempt contract
    # and existing pending handoff, rather than losing an opted-in refusal.
    assert scenario.transport.unresolve_attempts == 3
    assert scenario.registry().refusals_for_pr(REPOSITORY, PR_NUMBER) == {}
    assert scenario.registry().pending_for_pr(REPOSITORY, PR_NUMBER) == [THREAD_ID]
    for _ in range(2):
        assert retry_pending_stale_review_thread_rollbacks(scenario.client(), REPOSITORY, PR_NUMBER, registry=scenario.registry()) == [THREAD_ID]
        assert scenario.transport.unresolve_attempts == 4
        assert scenario.registry().refusals_for_pr(REPOSITORY, PR_NUMBER)[THREAD_ID].receipt_operation_key
