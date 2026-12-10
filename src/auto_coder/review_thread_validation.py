"""Independent validation of implementation-agent "addressed" claims on review threads.

Auto-Coder can delegate an unresolved PR review thread to a cloud implementation
agent (see :mod:`review_feedback_marker`). The agent may fix the reported defect
and reply with a machine-readable "addressed" claim, but it must never resolve
the GitHub thread itself. This module implements the independent side of that
protocol: selecting the eligible, explicitly claimed threads that a fresh
``backend_adversarial_validation`` run must also adjudicate, and resolving only
the ones the validator establishes are genuinely fixed on the still-current PR
head.

Fail-closed by construction:
- A thread whose root comment was not authored by a supported automated
  reviewer is never eligible, no matter what text or marker its replies
  contain (a human-review thread cannot be auto-adjudicated).
- A thread is only "claimed" when an eligible root AND an explicit versioned
  marker are both present; ordinary discussion never counts.
- Resolution requires a fresh, valid ``ADDRESSED`` disposition for the exact
  thread, the PR head unchanged since validation, a durably pending closure
  receipt, and a confirmed GitHub resolve mutation. Unknown effects or failed
  receipt cleanup remain explicit unfinished work even if GitHub is resolved.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Sequence, Set

from .adversarial_validator import CHANGE_PROVENANCE_CLARIFICATION_MARKER, ReviewThreadDisposition
from .canonical_pr_blocker_ledger import BlockerLedgerSnapshot
from .controller_identity_history import ControllerAttribution, ControllerAuthorSet, ControllerIdentityHistoryError, assert_active_controller_authority, assert_controller_authority, controller_author_set_for_client, controller_authority_scope
from .logger_config import get_logger
from .prompt_loader import render_prompt
from .review_feedback_marker import reply_claims_review_addressed
from .review_thread_closure_receipt import CLOSURE_RECEIPT_PREFIX, closure_receipt_lock, observe_closure_receipt, parse_owned_receipt, put_receipt
from .runtime_locks import LockAcquisitionTimeout
from .util.gh_cache import ReviewThread, ReviewThreadAuthorizationRefusal, ReviewThreadMutationUncertain

logger = get_logger(__name__)

# Legacy immutable risk events remain readable alongside mutable receipts.
# Both live on GitHub independently of local registry persistence.
STALE_BLOCKER_MARKER = "<!-- auto-coder-stale-review-thread-blocker:v1 -->"
STALE_BLOCKER_CLEARED_MARKER = "<!-- auto-coder-stale-review-thread-blocker-cleared:v1 -->"

# Second line of a historical STALE_BLOCKER_MARKER, recording the
# PR head the blocker was posted against. A later scan compares this to the
# PR's *current* head: if nothing has changed, the marker cannot represent an
# actual stale resolution (staleness only exists relative to a head that has
# since moved), so a failed close-out CLEARED write can never make a
# still-valid, current-head resolution look stale on a later run. A bare
# STALE_BLOCKER_MARKER with no head line (the legacy/unknown-provenance case)
# has no such information to compare against and is always treated as
# pending, matching the previous, more conservative behavior.
_STALE_BLOCKER_HEAD_LINE_PREFIX = "<!-- resolved-against-head: "
_STALE_BLOCKER_HEAD_RE = re.compile(re.escape(_STALE_BLOCKER_HEAD_LINE_PREFIX) + r"(?P<sha>\S+) -->$")


# Bounded attempts to revert a stale resolution (REQ-006/REQ-008): a single
# failed rollback attempt must not permanently leave a thread resolved
# against a disposition for a head that is no longer current.
UNRESOLVE_ROLLBACK_MAX_ATTEMPTS = 3


class StaleReviewThreadResolutionError(RuntimeError):
    """A thread was resolved against a stale head and could not be rolled back.

    The GitHub thread has already been marked resolved by a disposition that
    no longer corresponds to the PR's current head, and every rollback
    attempt failed or returned an unconfirmed response. This is a durable
    integrity problem, not a transient one to log and move past: the caller
    must treat it as a merge-blocking failure rather than silently
    continuing (REQ-006, REQ-008).
    """

    def __init__(self, thread_id: str, repo_name: str, pr_number: int) -> None:
        self.thread_id = thread_id
        self.repo_name = repo_name
        self.pr_number = pr_number
        super().__init__(f"Thread {thread_id} on {repo_name}#{pr_number} was resolved against a stale PR head and could not be rolled back to unresolved")


class StaleReviewThreadRegistryError(RuntimeError):
    """The stale-resolution registry's storage could not be trusted.

    Raised when the registry file exists but cannot be read or parsed
    (corruption, permissions, an I/O error, or unexpected content). A missing
    file legitimately means "no blockers recorded yet"; an existing-but-bad
    file must never be treated the same way, since it may be hiding a real
    blocker (REQ-006, REQ-008) — silently degrading to an empty registry
    would recreate the exact false-success this registry exists to prevent.
    """


@dataclass
class StaleReviewThreadBlocker:
    """Durable state for rollback, its transition, or marker cleanup work.

    Persisted so rollback failures and post-rollback marker cleanup survive
    separate ``_handle_pr_merge`` invocations and process restarts
    (REQ-006, REQ-008).
    """

    repository: str = ""
    pr_number: int = 0
    thread_id: str = ""
    state: str = "rollback_required"
    root_comment_database_id: Optional[int] = None
    receipt_operation_key: str = ""
    refused_sender: str = ""


class StaleReviewThreadRegistry:
    """Persistent store of stale rollbacks and their marker cleanup state."""

    _lock = threading.RLock()

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or Path.home() / ".auto-coder" / "stale_review_threads.json"

    @staticmethod
    def _key(repository: str, thread_id: str) -> str:
        return json.dumps([repository, thread_id], separators=(",", ":"))

    def _load(self) -> dict[str, dict[str, object]]:
        if not self.path.exists():
            # No file yet legitimately means "no blockers recorded" — this is
            # the only case allowed to return empty without raising.
            return {}
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StaleReviewThreadRegistryError(f"Could not read stale-review-thread registry at {self.path}: {exc}") from exc
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise StaleReviewThreadRegistryError(f"Stale-review-thread registry at {self.path} contains invalid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise StaleReviewThreadRegistryError(f"Stale-review-thread registry at {self.path} does not contain a JSON object")
        return value

    def _save(self, data: dict[str, dict[str, object]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(temporary, self.path)

    def record(self, repository: str, pr_number: int, thread_id: str) -> None:
        """Persist that ``thread_id`` is resolved against a stale head."""
        with self._lock:
            data = self._load()
            data[self._key(repository, thread_id)] = asdict(StaleReviewThreadBlocker(repository=repository, pr_number=pr_number, thread_id=thread_id))
            self._save(data)

    def record_marker_cleanup(self, repository: str, pr_number: int, thread_id: str, root_comment_database_id: int, *, receipt_operation_key: str = "") -> None:
        """Persist that rollback succeeded and only marker cleanup remains."""
        with self._lock:
            data = self._load()
            data[self._key(repository, thread_id)] = asdict(
                StaleReviewThreadBlocker(
                    repository=repository,
                    pr_number=pr_number,
                    thread_id=thread_id,
                    state="marker_cleanup_required",
                    root_comment_database_id=root_comment_database_id,
                    receipt_operation_key=receipt_operation_key,
                )
            )
            self._save(data)

    def record_rollback_transition(self, repository: str, pr_number: int, thread_id: str, root_comment_database_id: Optional[int], *, receipt_operation_key: str = "") -> None:
        """Persist an ambiguous rollback transition before mutating GitHub.

        If the process cannot durably record the mutation's outcome afterward,
        this state prevents a future run from applying the old blocker to a
        later legitimate resolution.
        """
        with self._lock:
            data = self._load()
            data[self._key(repository, thread_id)] = asdict(
                StaleReviewThreadBlocker(
                    repository=repository,
                    pr_number=pr_number,
                    thread_id=thread_id,
                    state="rollback_transition",
                    root_comment_database_id=root_comment_database_id,
                    receipt_operation_key=receipt_operation_key,
                )
            )
            self._save(data)

    def record_refusal(self, repository: str, pr_number: int, thread_id: str, root_id: int, operation_key: str, sender: str) -> None:
        """Retain exact refusal evidence without tokens or response messages."""
        with self._lock:
            data = self._load()
            data[self._key(repository, thread_id)] = asdict(
                StaleReviewThreadBlocker(
                    repository=repository,
                    pr_number=pr_number,
                    thread_id=thread_id,
                    state="authorization_refused",
                    root_comment_database_id=root_id,
                    receipt_operation_key=operation_key,
                    refused_sender=sender,
                )
            )
            self._save(data)

    def record_resolution_refusal(self, repository: str, pr_number: int, thread_id: str, root_id: int, closure_key: str, sender: str) -> None:
        """Retain a definitive ordinary resolve refusal for one closure identity."""
        with self._lock:
            data = self._load()
            data[self._key(repository, thread_id)] = asdict(
                StaleReviewThreadBlocker(
                    repository=repository,
                    pr_number=pr_number,
                    thread_id=thread_id,
                    state="resolution_authorization_refused",
                    root_comment_database_id=root_id,
                    receipt_operation_key=closure_key,
                    refused_sender=sender,
                )
            )
            self._save(data)

    def refusals_for_pr(self, repository: str, pr_number: int) -> dict[str, StaleReviewThreadBlocker]:
        return {row.thread_id: row for row in self._records_for_pr(repository, pr_number) if row.state == "authorization_refused"}

    def resolution_refusals_for_pr(self, repository: str, pr_number: int) -> dict[str, StaleReviewThreadBlocker]:
        """Return definitive ordinary resolve refusals, keyed by exact thread."""
        return {row.thread_id: row for row in self._records_for_pr(repository, pr_number) if row.state == "resolution_authorization_refused"}

    def clear(self, repository: str, thread_id: str) -> None:
        """Remove a blocker once GitHub confirms the thread is unresolved."""
        with self._lock:
            assert_active_controller_authority()
            data = self._load()
            key = self._key(repository, thread_id)
            if key not in data:
                return
            del data[key]
            self._save(data)

    def _records_for_pr(self, repository: str, pr_number: int) -> List[StaleReviewThreadBlocker]:
        """Load and validate every registry record, returning this PR's rows.

        Every entry in the file is validated structurally, not just entries
        matching this PR: a syntactically valid JSON object containing a
        malformed entry (missing/mistyped fields, e.g. from a bug or manual
        edit) could otherwise silently hide a real blocker for this or any
        other PR, which is exactly the false-success this registry exists
        to prevent (REQ-006, REQ-008).
        """
        with self._lock:
            data = self._load()
        records: List[StaleReviewThreadBlocker] = []
        for key, value in data.items():
            if not isinstance(value, dict) or not isinstance(value.get("repository"), str) or not isinstance(value.get("pr_number"), int) or isinstance(value.get("pr_number"), bool) or not isinstance(value.get("thread_id"), str) or not value.get("thread_id"):
                raise StaleReviewThreadRegistryError(f"Stale-review-thread registry at {self.path} contains a malformed entry for key {key!r}")
            state = value.get("state", "rollback_required")
            root_comment_database_id = value.get("root_comment_database_id")
            receipt_operation_key = value.get("receipt_operation_key", "")
            refused_sender = value.get("refused_sender", "")
            if not isinstance(refused_sender, str):
                raise StaleReviewThreadRegistryError("Invalid refused sender evidence")
            if not isinstance(receipt_operation_key, str):
                raise StaleReviewThreadRegistryError(f"Stale-review-thread registry at {self.path} contains invalid receipt-operation data for key {key!r}")
            if not isinstance(state, str) or state not in {"rollback_required", "rollback_transition", "marker_cleanup_required", "authorization_refused", "resolution_authorization_refused"}:
                raise StaleReviewThreadRegistryError(f"Stale-review-thread registry at {self.path} contains an invalid state for key {key!r}")
            if root_comment_database_id is not None and (not isinstance(root_comment_database_id, int) or isinstance(root_comment_database_id, bool)):
                raise StaleReviewThreadRegistryError(f"Stale-review-thread registry at {self.path} contains invalid root-comment data for key {key!r}")
            if state == "marker_cleanup_required" and root_comment_database_id is None:
                raise StaleReviewThreadRegistryError(f"Stale-review-thread registry at {self.path} contains invalid marker-cleanup data for key {key!r}")
            if value["repository"] == repository and value["pr_number"] == pr_number:
                records.append(
                    StaleReviewThreadBlocker(
                        repository=repository,
                        pr_number=pr_number,
                        thread_id=str(value["thread_id"]),
                        state=str(state),
                        root_comment_database_id=root_comment_database_id if isinstance(root_comment_database_id, int) else None,
                        receipt_operation_key=receipt_operation_key,
                        refused_sender=refused_sender,
                    )
                )
        return records

    def pending_for_pr(self, repository: str, pr_number: int) -> List[str]:
        """Return stale thread IDs whose rollback is still required."""
        return [record.thread_id for record in self._records_for_pr(repository, pr_number) if record.state in {"rollback_required", "authorization_refused"}]

    def marker_cleanup_pending_for_pr(self, repository: str, pr_number: int) -> dict[str, int]:
        """Return rolled-back threads that only need a CLEARED marker reply."""
        return {record.thread_id: record.root_comment_database_id for record in self._records_for_pr(repository, pr_number) if record.state == "marker_cleanup_required" and record.root_comment_database_id is not None}

    def rollback_transitions_for_pr(self, repository: str, pr_number: int) -> dict[str, Optional[int]]:
        """Return ambiguous transitions for authoritative reconciliation."""
        return {record.thread_id: record.root_comment_database_id for record in self._records_for_pr(repository, pr_number) if record.state == "rollback_transition"}

    def receipt_operation_keys_for_pr(self, repository: str, pr_number: int) -> dict[str, str]:
        """Bind cleanup authority to the operation whose rollback was recorded."""
        return {record.thread_id: record.receipt_operation_key for record in self._records_for_pr(repository, pr_number) if record.receipt_operation_key}


def _find_github_stale_blockers(github_client: Any, repo_name: str, pr_number: int, *, author_set: Optional[ControllerAuthorSet] = None, refused_resolution_thread_ids: frozenset[str] = frozenset()) -> tuple[dict[str, Optional[int]], List[str], List[ReviewThread]]:
    """Scan resolved threads for pending receipts and legacy risk events.

    Returns ``(pending, incomplete_thread_ids, threads)``. ``pending`` maps a
    confirmed-blocked thread ID to its root comment's database ID (for
    posting the cleared-marker reply later, when available). This is an
    independent durability layer that lives on GitHub rather than local
    disk: a marker reply survives a local registry write failure and a
    process restart because it is in a different failure domain, and may be
    the only surviving evidence of a stale resolution (REQ-006, REQ-008).

    A thread's state is derived chronologically from trusted events: the
    *latest* marker (BLOCKER or CLEARED) authored by the identity proven by
    this GitHub client's credential wins. Exact marker text from any other
    author is ignored. Only resolved threads are considered, since an
    unresolved thread is already caught by the ordinary unresolved-thread
    gate regardless of any marker.

    Marker recognition requires an *exact* match (a comment body, stripped
    of surrounding whitespace, equal to the marker constant) rather than a
    substring search. Ordinary review discussion — including this very
    feature's own review thread — routinely quotes marker text in prose
    (e.g. "the CLEARED marker has not been posted yet"), and substring
    matching would let such prose silently create or clear blocker state.

    A thread whose comment list is truncated (``comments_truncated``) has an
    unknown latest state even when a BLOCKER is visible: an unfetched later
    page may contain its matching CLEARED event. Such threads are returned
    only in ``incomplete_thread_ids`` so the caller fails closed for merge
    processing (REQ-008) without mutating them from partial evidence.

    A head-bound legacy ``STALE_BLOCKER_MARKER`` records the PR head it was
    posted against. If that recorded
    head still equals the PR's *current* head, nothing has changed since the
    marker was posted, so it cannot represent an actual stale resolution
    (staleness is only meaningful relative to a head that has since moved):
    such a thread is not reported as pending. This is what keeps a failed
    close-out ``STALE_BLOCKER_CLEARED_MARKER`` write from making a
    still-valid, current-head resolution look stale on a later run. A bare,
    headless ``STALE_BLOCKER_MARKER`` (legacy/unknown provenance) or a
    failure to determine the current head fails the scan closed. When a
    head-bound marker is compared with the current head, a second
    authoritative lookup after every thread has been scanned must return the
    same head. This brackets the marker decision with a stable head snapshot
    so a push during the scan cannot make a just-dismissed marker stale.
    """
    threads = github_client.get_pr_review_threads_strict(repo_name, pr_number)
    pending: dict[str, Optional[int]] = {}
    incomplete_thread_ids: List[str] = []
    current_head_sha: Optional[str] = None
    current_head_fetched = False
    trusted_marker_authors = author_set

    def _current_head() -> Optional[str]:
        nonlocal current_head_sha, current_head_fetched
        if not current_head_fetched:
            current_head_fetched = True
            current_head_sha = github_client.get_pull_request_head_sha_strict(repo_name, pr_number)
        return current_head_sha

    def _trusted_marker_author_set():
        nonlocal trusted_marker_authors
        if trusted_marker_authors is None:
            trusted_marker_authors = controller_author_set_for_client(github_client, repo_name)
        return trusted_marker_authors

    for thread in threads:
        comments = thread.comments or []
        has_receipt = any((comment.body or "").lstrip().startswith(CLOSURE_RECEIPT_PREFIX) for comment in comments)
        if not thread.is_resolved and not has_receipt:
            continue
        if thread.comments_truncated:
            incomplete_thread_ids.append(thread.id)
            continue
        root_comment_database_id = comments[0].database_id if comments else None
        # Mutable receipts are independent risk records, not chronological
        # BLOCKER/CLEARED events: editing a comment does not change its position.
        if has_receipt:
            receipt = parse_owned_receipt(thread, _trusted_marker_author_set(), pr_number=pr_number)
            if receipt is not None:
                if receipt.api_origin != "https://api.github.com" or receipt.repository.casefold() != repo_name.casefold() or receipt.pr_number != pr_number:
                    raise RuntimeError(f"Closure receipt namespace does not match {repo_name}#{pr_number}")
                if receipt.phase == "ROLLBACK_REQUIRED":
                    # Publication failure requires reopening even at the same
                    # head. This is not an unresolved completion PATCH, and an
                    # already-unresolved effect still needs receipt cleanup.
                    pending[thread.id] = root_comment_database_id
                elif thread.id not in refused_resolution_thread_ids and thread.is_resolved and receipt.phase == "PENDING" and receipt.validated_head_sha != _current_head():
                    # A definitive ordinary refusal proves no controller
                    # resolve effect. Rotation cannot convert its pending
                    # receipt into stale-effect evidence. Independent required
                    # rollbacks and trusted markers still take their own paths.
                    pending[thread.id] = root_comment_database_id
        if not thread.is_resolved:
            continue
        # None = no active blocker marker seen yet; "" = a legacy/headless
        # blocker marker (always pending); otherwise the head it was posted
        # against.
        latest_blocker_head: Optional[str] = None
        for comment in comments:
            body = (comment.body or "").strip()
            if not (body == STALE_BLOCKER_CLEARED_MARKER or body == STALE_BLOCKER_MARKER or body.startswith(f"{STALE_BLOCKER_MARKER}\n")):
                continue
            attribution = _trusted_marker_author_set().classify(comment.author_id, comment.author_login, relevant=True)
            if attribution is ControllerAttribution.UNATTRIBUTED_RELEVANT:
                raise RuntimeError(f"Historical stale-marker authorship is unavailable for thread {thread.id}")
            if attribution not in (ControllerAttribution.CURRENT, ControllerAttribution.PRIOR):
                continue
            if body == STALE_BLOCKER_CLEARED_MARKER:
                latest_blocker_head = None
            elif body == STALE_BLOCKER_MARKER:
                latest_blocker_head = ""
            elif body.startswith(STALE_BLOCKER_MARKER):
                match = _STALE_BLOCKER_HEAD_RE.search(body)
                latest_blocker_head = match.group("sha") if match else ""
        if latest_blocker_head is None:
            continue
        if latest_blocker_head and latest_blocker_head == _current_head():
            # Nothing has changed since this marker was posted; not stale.
            continue
        pending[thread.id] = root_comment_database_id

    if current_head_fetched:
        final_head_sha = github_client.get_pull_request_head_sha_strict(repo_name, pr_number)
        if final_head_sha != current_head_sha:
            raise RuntimeError(f"PR #{pr_number} head changed while scanning stale-resolution markers " f"({current_head_sha} -> {final_head_sha})")
    if trusted_marker_authors is not None:
        assert_controller_authority(github_client, repo_name, trusted_marker_authors)
    return pending, incomplete_thread_ids, threads


def retry_pending_stale_review_thread_rollbacks(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    registry: Optional[StaleReviewThreadRegistry] = None,
) -> List[str]:
    """Serialize recovery with ordinary closure and publication rollback."""
    try:
        with closure_receipt_lock(repo_name, pr_number), controller_authority_scope(github_client, repo_name) as author_set:
            return _retry_pending_stale_review_thread_rollbacks(github_client, repo_name, pr_number, registry, author_set=author_set)
    except (LockAcquisitionTimeout, OSError, ControllerIdentityHistoryError) as exc:
        raise StaleReviewThreadRegistryError(f"Closure receipt recovery is deferred for {repo_name}#{pr_number}: {exc}") from exc


def _legacy_marker_active(thread: ReviewThread, author_set: ControllerAuthorSet) -> bool:
    """Preserve legacy chronology across all attributable controller authors."""
    active = False
    for comment in thread.comments:
        body = (comment.body or "").strip()
        if body != STALE_BLOCKER_CLEARED_MARKER and body != STALE_BLOCKER_MARKER and not body.startswith(f"{STALE_BLOCKER_MARKER}\n"):
            continue
        attribution = author_set.classify(comment.author_id, comment.author_login, relevant=True)
        if attribution is ControllerAttribution.UNATTRIBUTED_RELEVANT:
            raise ControllerIdentityHistoryError(f"Historical stale-marker authorship is unavailable for thread {thread.id}")
        if attribution in (ControllerAttribution.CURRENT, ControllerAttribution.PRIOR):
            active = body != STALE_BLOCKER_CLEARED_MARKER
    return active


def _finish_rollback_markers(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    thread_id: str,
    root_comment_database_id: int,
    *,
    confirmed_rollback_operation_key: str = "",
    author_set: ControllerAuthorSet,
) -> bool:
    """Retire observed rollback obligations; return whether newer work remains."""
    observation = observe_closure_receipt(github_client, repo_name, pr_number, thread_id, root_comment_database_id)
    assert_controller_authority(github_client, repo_name, author_set)
    receipt = observation.receipt
    newer_operation = receipt is not None and bool(confirmed_rollback_operation_key) and receipt.operation_key != confirmed_rollback_operation_key
    if newer_operation:
        # Cleanup of an older operation cannot rewrite a newer receipt.
        pass
    elif receipt is not None and not observation.thread.is_resolved and receipt.phase != "ROLLED_BACK":
        observation = put_receipt(github_client, observation, replace(receipt, phase="ROLLED_BACK"))
    elif receipt is not None and observation.thread.is_resolved and receipt.phase in ("PENDING", "ROLLBACK_REQUIRED"):
        # A durable confirmed rollback may finish its own old receipt after
        # another actor legitimately resolves the thread. It cannot authorize
        # another unresolve or retire a different pending operation.
        if not confirmed_rollback_operation_key:
            raise RuntimeError(f"Thread {thread_id} has a pending resolved receipt; rollback cleanup cannot clear it")
        observation = put_receipt(
            github_client,
            observation,
            replace(receipt, phase="ROLLED_BACK"),
            confirmed_rollback_operation_key=confirmed_rollback_operation_key,
        )

    legacy_active = _legacy_marker_active(observation.thread, author_set)
    if legacy_active:
        if newer_operation:
            # The old cleanup does not own a newer receipt or its legacy risk.
            return True
        # Mixed histories retain a separate legacy obligation. A completed
        # mutable receipt cannot silently cancel that event.
        assert_controller_authority(github_client, repo_name, author_set)
        write_error: Optional[Exception] = None
        try:
            github_client.reply_to_review_thread(repo_name, pr_number, root_comment_database_id, STALE_BLOCKER_CLEARED_MARKER)
        except Exception as exc:
            write_error = exc
        confirmed = observe_closure_receipt(github_client, repo_name, pr_number, thread_id, root_comment_database_id)
        if _legacy_marker_active(confirmed.thread, author_set):
            raise RuntimeError("GitHub did not confirm the cleared historical stale marker; check the active controller's comment permission") from write_error
    assert_controller_authority(github_client, repo_name, author_set)
    return newer_operation and receipt is not None and (receipt.phase == "ROLLBACK_REQUIRED" or (receipt.phase == "PENDING" and observation.thread.is_resolved))


def _rollback_sender(authors: ControllerAuthorSet) -> str:
    """Use verified public sender identity only; unknown identity cannot retry."""
    identity = authors.current
    if type(identity.account_id) is not int or identity.account_id <= 0:
        return ""
    return hashlib.sha256(json.dumps([authors.api_origin, authors.repository, identity.account_id, identity.app_id]).encode()).hexdigest()


def _retry_pending_stale_review_thread_rollbacks(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    registry: Optional[StaleReviewThreadRegistry] = None,
    *,
    author_set: ControllerAuthorSet,
) -> List[str]:
    """Retry every persisted stale-resolution rollback for this PR.

    Called on every processing run so a rollback failure from an earlier run
    is retried rather than forgotten. Blockers are gathered from both the
    local registry and an independent GitHub-side marker scan, so a rollback
    failure survives even a local registry write failure combined with a
    process restart (REQ-006, REQ-008). A thread's blocker is cleared only
    once GitHub explicitly confirms it is unresolved; every failure or
    unconfirmed response leaves it recorded. Returns the thread IDs that are
    still blocked after this attempt — callers must refuse to merge while
    this is non-empty.
    """
    registry = registry or StaleReviewThreadRegistry()
    refusals = registry.refusals_for_pr(repo_name, pr_number)
    resolution_refusals = registry.resolution_refusals_for_pr(repo_name, pr_number)
    sender = _rollback_sender(author_set)
    local_pending = registry.pending_for_pr(repo_name, pr_number)
    marker_cleanup_pending = registry.marker_cleanup_pending_for_pr(repo_name, pr_number)
    rollback_transitions = registry.rollback_transitions_for_pr(repo_name, pr_number)
    receipt_operation_keys = registry.receipt_operation_keys_for_pr(repo_name, pr_number)
    try:
        github_pending, incomplete_thread_ids, github_threads = _find_github_stale_blockers(github_client, repo_name, pr_number, author_set=author_set, refused_resolution_thread_ids=frozenset(resolution_refusals))
    except StaleReviewThreadRegistryError:
        raise
    except Exception as exc:
        # The GitHub-side marker may be the *only* surviving evidence of a
        # stale resolution (the local registry write can itself have
        # failed), so a lookup failure here must fail closed exactly like a
        # corrupt local registry, not be treated as "no blockers" (REQ-006,
        # REQ-008).
        raise StaleReviewThreadRegistryError(f"Could not scan GitHub review threads for stale-resolution markers on PR #{pr_number}: {exc}") from exc

    if incomplete_thread_ids:
        # These threads have truncated comment lists, so their latest marker
        # state is unknown regardless of which events are visible. Fail
        # closed (REQ-008) without mutating GitHub from partial evidence.
        raise StaleReviewThreadRegistryError(f"Could not fully scan review thread(s) {', '.join(incomplete_thread_ids)} for stale-resolution markers on PR #{pr_number}: comment list truncated")

    all_pending: dict[str, Optional[int]] = dict.fromkeys(local_pending, None)
    all_pending.update(github_pending)
    # Ordinary closure owns refusal settlement under both current and rotated
    # verified senders. Do not infer completion from its PENDING receipt here.
    # all_pending still contains independently established rollback work.
    protected_resolution_refusals = set(resolution_refusals)
    for thread_id, root_id in tuple(all_pending.items()):
        matches = [thread for thread in github_threads if thread.id == thread_id]
        if root_id is None and len(matches) == 1 and matches[0].comments:
            all_pending[thread_id] = matches[0].comments[0].database_id
    for thread_id in marker_cleanup_pending:
        # A confirmed rollback owns this old marker. It must never attach to
        # a later legitimate resolution and authorize another unresolve.
        all_pending.pop(thread_id, None)
    for thread_id in rollback_transitions:
        all_pending.pop(thread_id, None)

    still_blocked: List[str] = []
    for thread_id, cleanup_root_comment_database_id in marker_cleanup_pending.items():
        try:
            newer_pending = _finish_rollback_markers(
                github_client,
                repo_name,
                pr_number,
                thread_id,
                cleanup_root_comment_database_id,
                confirmed_rollback_operation_key=receipt_operation_keys.get(thread_id, ""),
                author_set=author_set,
            )
            assert_controller_authority(github_client, repo_name, author_set)
            registry.clear(repo_name, thread_id)
            if newer_pending:
                still_blocked.append(thread_id)
        except Exception as exc:
            logger.error(f"Could not finish stale-marker cleanup for rolled-back thread {thread_id} on PR #{pr_number}: {exc}")
            still_blocked.append(thread_id)

    for thread_id, transition_root_comment_database_id in rollback_transitions.items():
        exact_matches = [thread for thread in github_threads if thread.id == thread_id]
        if len(exact_matches) != 1:
            logger.error(f"Could not reconcile rollback transition for thread {thread_id} on PR #{pr_number}: " f"expected exactly one authoritative thread, found {len(exact_matches)}")
            still_blocked.append(thread_id)
            continue

        if exact_matches[0].is_resolved:
            # The guarded rollback did not run or did not take effect. Keep
            # the existing transition durable while retrying it below.
            all_pending[thread_id] = transition_root_comment_database_id
            continue

        # GitHub now explicitly confirms the exact thread is unresolved, so
        # the ambiguous mutation outcome has converged. Retire its marker
        # without ever issuing another unresolve against this thread.
        if transition_root_comment_database_id is not None:
            try:
                _finish_rollback_markers(github_client, repo_name, pr_number, thread_id, transition_root_comment_database_id, author_set=author_set)
            except Exception as exc:
                logger.error(f"Confirmed thread {thread_id} unresolved on PR #{pr_number} but could not post the cleared marker: {exc}")
                try:
                    registry.record_marker_cleanup(
                        repo_name,
                        pr_number,
                        thread_id,
                        transition_root_comment_database_id,
                        receipt_operation_key=receipt_operation_keys.get(thread_id, ""),
                    )
                except Exception as persist_exc:
                    logger.error(f"Could not record marker cleanup for reconciled thread {thread_id} on PR #{pr_number}; " f"the fail-closed rollback transition remains: {persist_exc}")
                still_blocked.append(thread_id)
                continue
        try:
            assert_controller_authority(github_client, repo_name, author_set)
            registry.clear(repo_name, thread_id)
        except Exception as exc:
            logger.error(f"Could not retire reconciled rollback transition for thread {thread_id} on PR #{pr_number}: {exc}")
            still_blocked.append(thread_id)

    for thread_id, root_comment_database_id in all_pending.items():
        exact_matches = [thread for thread in github_threads if thread.id == thread_id]
        if len(exact_matches) != 1 or root_comment_database_id is None:
            logger.error(f"Could not confirm the exact thread/root before stale rollback of {thread_id} on PR #{pr_number}")
            still_blocked.append(thread_id)
            continue
        operation_key = receipt_operation_keys.get(thread_id, "")
        if root_comment_database_id is not None:
            try:
                observation = observe_closure_receipt(github_client, repo_name, pr_number, thread_id, root_comment_database_id)
                if observation.receipt is not None:
                    operation_key = observation.receipt.operation_key
            except Exception as exc:
                logger.error(f"Could not reconcile receipt before stale rollback of thread {thread_id} on PR #{pr_number}: {exc}")
                still_blocked.append(thread_id)
                continue
        refusal = refusals.get(thread_id)
        if refusal is not None and (operation_key != refusal.receipt_operation_key or root_comment_database_id != refusal.root_comment_database_id):
            logger.warning(f"Thread {thread_id}: refused rollback identity could not be reconciled; retain blocker")
            still_blocked.append(thread_id)
            continue
        if observation.thread.is_resolved and refusal is not None:
            # Native readback must precede suppression. A new PR head or
            # history declaration is not a verified sender change.
            changed_sender = bool(sender and refusal.refused_sender and sender != refusal.refused_sender)
            if not changed_sender:
                logger.warning(f"Thread {thread_id}: GitHub authorization refused; retry requires a verified sender change; rollback remains blocked")
                still_blocked.append(thread_id)
                continue
        try:
            registry.record_rollback_transition(repo_name, pr_number, thread_id, root_comment_database_id, receipt_operation_key=operation_key)
        except Exception as exc:
            raise StaleReviewThreadRegistryError(f"Could not durably prepare stale rollback of thread {thread_id} on PR #{pr_number}: {exc}") from exc

        try:
            if observation.thread.is_resolved:
                assert_controller_authority(github_client, repo_name, author_set)
                github_client.unresolve_review_thread(thread_id, stale_rollback=True)
        except Exception as exc:
            logger.error(f"Retry to revert stale resolution of thread {thread_id} on PR #{pr_number} failed: {exc}")
            try:
                if isinstance(exc, ReviewThreadAuthorizationRefusal) and exc.thread_id == thread_id:
                    registry.record_refusal(repo_name, pr_number, thread_id, root_comment_database_id, operation_key, sender)
                elif not isinstance(exc, ReviewThreadMutationUncertain):
                    registry.record(repo_name, pr_number, thread_id)
            except Exception as persist_exc:
                logger.error(f"Could not restore rollback-required state for thread {thread_id} on PR #{pr_number}; the fail-closed rollback transition remains: {persist_exc}")
            still_blocked.append(thread_id)
            continue

        if root_comment_database_id is not None:
            try:
                _finish_rollback_markers(github_client, repo_name, pr_number, thread_id, root_comment_database_id, author_set=author_set)
            except Exception as exc:
                logger.error(f"Reverted thread {thread_id} on PR #{pr_number} but could not post the cleared marker: {exc}")
                try:
                    registry.record_marker_cleanup(repo_name, pr_number, thread_id, root_comment_database_id, receipt_operation_key=operation_key)
                except Exception as persist_exc:
                    logger.error(f"Could not record marker cleanup for thread {thread_id} on PR #{pr_number}; the fail-closed rollback transition remains: {persist_exc}")
                still_blocked.append(thread_id)
                continue
        try:
            assert_controller_authority(github_client, repo_name, author_set)
            registry.clear(repo_name, thread_id)
        except Exception as exc:
            logger.error(f"Reverted thread {thread_id} on PR #{pr_number} but could not clear its local registry entry: {exc}")
            still_blocked.append(thread_id)
    # A resolved pending receipt can also mean that resolve succeeded but its
    # response or terminal update was lost. Recover that effect at the exact
    # current head without supplying a new independent disposition or resolve.
    handled_thread_ids = set(all_pending) | set(marker_cleanup_pending) | set(rollback_transitions) | set(still_blocked) | protected_resolution_refusals
    for thread in github_threads:
        if thread.id in handled_thread_ids or not thread.is_resolved or not any((comment.body or "").lstrip().startswith(CLOSURE_RECEIPT_PREFIX) for comment in thread.comments):
            continue
        try:
            root_id = thread.comments[0].database_id
            if root_id is None:
                raise RuntimeError("Resolved receipt thread has no root identity")
            observation = observe_closure_receipt(github_client, repo_name, pr_number, thread.id, root_id)
            receipt = observation.receipt
            if receipt is not None and receipt.phase == "PENDING":
                current_head = github_client.get_pull_request_head_sha_strict(repo_name, pr_number)
                if not observation.thread.is_resolved or current_head != receipt.validated_head_sha:
                    raise RuntimeError("Pending receipt no longer has a confirmed current-head resolution")
                put_receipt(github_client, observation, replace(receipt, phase="RESOLVED"))
        except Exception as exc:
            logger.error(f"Could not finish resolved receipt for thread {thread.id} on PR #{pr_number}: {exc}")
            still_blocked.append(thread.id)
    assert_controller_authority(github_client, repo_name, author_set)
    return still_blocked


_BLOCKER_ID_RE = re.compile(r"(?:Blocker identity:\s*`?([^`\s\n]+)`?|blocker_id[=:]\s*`?([^`\s\n]+)`?)", re.IGNORECASE)
_GAP_ID_RE = re.compile(r"(?:Gap identity:\s*`?([^`\s\n]+)`?|gap_id[=:]\s*`?([^`\s\n]+)`?|TEST_ORACLE_GAP\s+([a-zA-Z0-9_-]+))", re.IGNORECASE)


@dataclass(frozen=True)
class ClaimedReviewThread:
    """One unresolved review thread eligible for independent adjudication."""

    thread_id: str = ""
    root_comment_database_id: Optional[int] = None
    root_author_login: str = ""
    original_finding: str = ""
    discussion: str = ""
    discussion_evidence_digest: str = ""
    is_change_provenance: bool = False
    claim_evidence: str = ""
    revalidation_after_head_change: bool = False
    revalidation_forced: bool = False
    revalidation_discussion: bool = False
    revalidation_after_pass: bool = False
    blocker_ids: tuple[str, ...] = ()
    concern_ids: tuple[str, ...] = ()
    authoritative_boundary: str = ""
    category: str = ""


@dataclass(frozen=True)
class ReviewThreadClassification:
    """Result of splitting unresolved review threads into claimed vs. blocking."""

    claimed: Sequence[ClaimedReviewThread] = field(default_factory=tuple)
    blocking_unresolved_count: int = 0


def classify_review_threads(
    threads: Iterable[ReviewThread],
    eligible_author_ids: Set[int],
    *,
    snapshot: Optional[Any] = None,
    authenticated_controller_login: str | ControllerAuthorSet = "",
) -> ReviewThreadClassification:
    """Split unresolved review threads into claimed-addressed and ordinary blockers.

    A thread is "claimed" only when its root (first) comment was authored by a
    stable GitHub identity ID in ``eligible_author_ids`` AND at least one *reply after the
    root* carries the explicit Auto-Coder addressed marker (REQ-001). The root
    comment itself is excluded from marker detection: it is the original
    review finding, not an implementation-agent claim, so a reviewer that
    happens to quote or emit the marker text in its finding must never make
    its own thread look claimed (AC-011). Every other unresolved thread —
    including one where an ineligible/human thread merely contains a copied
    marker string, or where the full discussion could not be retrieved
    (``comments_truncated``) — counts as an ordinary blocker (REQ-008 fails
    closed on incomplete evidence).
    """
    claimed: List[ClaimedReviewThread] = []
    blocking_unresolved_count = 0

    for thread in threads:
        if thread.is_resolved:
            continue

        comments = thread.comments or []
        if not comments or thread.comments_truncated:
            blocking_unresolved_count += 1
            continue

        root = comments[0]
        is_eligible = root.author_id is not None and root.author_id in eligible_author_ids
        claim_comments = [comment for comment in comments[1:] if reply_claims_review_addressed(comment.body)]
        has_claim = bool(claim_comments)

        if is_eligible and has_claim:
            discussion = "\n\n".join(f"{comment.author_login or '(unknown author)'}: {comment.body}" for comment in comments)
            blocker_ids: list[str] = []
            concern_ids: list[str] = []
            authoritative_boundary = ""
            category = ""

            if snapshot is not None:
                root_id_str = str(root.database_id) if root.database_id is not None else None
                matching = []
                if root_id_str:
                    matching.extend(snapshot.get_blockers_for_alias("github_root_comment", root_id_str))
                    matching.extend(snapshot.get_blockers_for_alias("root_comment_id", root_id_str))
                matching.extend(snapshot.get_blockers_for_alias("github_thread", thread.id))
                for b in matching:
                    if b.blocker_id not in blocker_ids:
                        blocker_ids.append(b.blocker_id)
                    if b.authoritative_boundary and not authoritative_boundary:
                        authoritative_boundary = b.authoritative_boundary
                    if b.category and not category:
                        category = b.category
                    for c in b.concern_ids or b.accepted_scope.concern_ids:
                        if c not in concern_ids:
                            concern_ids.append(c)

            if not blocker_ids:
                match = _BLOCKER_ID_RE.search(root.body)
                if match:
                    bid = match.group(1) or match.group(2)
                    if bid and bid not in blocker_ids:
                        blocker_ids.append(bid)
                gap_match = _GAP_ID_RE.search(root.body)
                if gap_match:
                    category = "TEST_ORACLE"

            claimed.append(
                ClaimedReviewThread(
                    thread_id=thread.id,
                    root_comment_database_id=root.database_id,
                    root_author_login=root.author_login,
                    original_finding=root.body,
                    discussion=discussion,
                    discussion_evidence_digest=substantive_discussion_digest(thread, authenticated_controller_login),
                    is_change_provenance=CHANGE_PROVENANCE_CLARIFICATION_MARKER in root.body,
                    claim_evidence="\n\n".join(f"{comment.author_login or '(unknown author)'}: {comment.body}" for comment in claim_comments),
                    blocker_ids=tuple(blocker_ids),
                    concern_ids=tuple(concern_ids),
                    authoritative_boundary=authoritative_boundary,
                    category=category,
                )
            )
        else:
            blocking_unresolved_count += 1

    return ReviewThreadClassification(claimed=tuple(claimed), blocking_unresolved_count=blocking_unresolved_count)


def substantive_discussion_digest(thread: ReviewThread, authenticated_controller_login: str | ControllerAuthorSet) -> str:
    """Bind complete native discussion, excluding only the valid owned receipt.

    The projection deliberately uses stable comment and author identities plus
    exact content. Marker-looking text from any other author remains substantive.
    Invalid or ambiguous owned receipt state raises through ``parse_owned_receipt``
    so it can never be mistaken for unchanged evidence.
    """
    if not thread.comments or thread.comments_truncated:
        raise ValueError("Review-thread discussion evidence is incomplete")
    # Without authenticated controller identity, retain every comment. If one
    # was actually an owned receipt, the later authenticated authority check
    # conservatively mismatches instead of excluding unproven housekeeping.
    receipt = parse_owned_receipt(thread, authenticated_controller_login) if authenticated_controller_login else None
    receipt_comment_id = receipt.comment_id if receipt is not None else None
    comments = []
    for comment in thread.comments:
        if receipt_comment_id is not None and comment.database_id == receipt_comment_id:
            continue
        if comment.database_id is None or (comment.author_id is None and not comment.author_login.strip()):
            raise ValueError("Review-thread discussion identity is incomplete")
        comments.append(
            {
                "comment_id": comment.database_id,
                "author": {"database_id": comment.author_id, "login": comment.author_login},
                "body": comment.body,
                "in_reply_to_id": comment.in_reply_to_id,
            }
        )
    payload = {"version": 1, "thread_id": thread.id, "root_id": thread.comments[0].database_id, "comments": comments}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def is_change_provenance_thread(thread: ReviewThread) -> bool:
    """Return whether an unresolved thread is an implementer provenance question."""
    return bool(thread.comments and CHANGE_PROVENANCE_CLARIFICATION_MARKER in thread.comments[0].body)


def change_provenance_reply_fingerprint(claimed: Sequence[ClaimedReviewThread]) -> str:
    """Return a durable marker for the exact provenance replies reviewed this run."""
    discussions = [f"{thread.thread_id}\n{thread.claim_evidence}" for thread in claimed if thread.is_change_provenance]
    if not discussions:
        return ""
    digest = hashlib.sha256("\n\n".join(sorted(discussions)).encode("utf-8", errors="replace")).hexdigest()[:20]
    return f"<!-- auto-coder-change-provenance-evidence:v1:{digest} -->"


def render_claimed_review_threads_section(claimed: Sequence[ClaimedReviewThread], *, snapshot: Optional[BlockerLedgerSnapshot] = None, pending_local_correction: bool = False) -> str:
    """Render the evidence block the adversarial-validation prompt injects.

    Only threads listed here may receive a ``thread_dispositions`` entry; the
    prompt instructs the validator not to invent dispositions for any other
    thread ID (REQ-001, REQ-002).
    """
    if not claimed:
        return "(No claimed-addressed review threads for this run.)"

    # Use the resolver's exact alias association, including historical and compound
    # roots, so the reviewer sees the same immutable scope closure will enforce.
    from .pr_blocker_closure import extract_closure_candidates

    candidates = extract_closure_candidates(claimed, snapshot=snapshot)
    blocks = []
    for thread in claimed:
        if pending_local_correction:
            heading = render_prompt("pr.local_repair_verification_heading", include_header=False)
            discussion_label = render_prompt("pr.local_repair_verification_discussion", include_header=False)
        elif thread.is_change_provenance:
            heading = "Change-provenance clarification"
            discussion_label = "Full thread discussion (chronological, includes the implementation-agent addressed claim and rationale):"
        elif thread.revalidation_discussion:
            heading = render_prompt("pr.review_thread_discussion_revalidation_heading", include_header=False)
            discussion_label = render_prompt("pr.review_thread_discussion_revalidation_discussion", include_header=False)
        elif thread.revalidation_after_head_change:
            heading = "Older-head adversarial finding requiring revalidation"
            discussion_label = "Full thread discussion (chronological; no implementation-agent reply is required for this revalidation):"
        elif thread.revalidation_forced:
            heading = "Forced adversarial-validation revalidation (explicit --force)"
            discussion_label = "Full thread discussion (chronological; this is an explicit forced same-head " "revalidation, not evidence that the head changed or that an implementer replied; " "no implementation-agent reply is required):"
        elif thread.revalidation_after_pass:
            heading = render_prompt("pr.review_thread_after_pass_heading", include_header=False)
            discussion_label = render_prompt("pr.review_thread_after_pass_discussion", include_header=False)
        else:
            heading = "Claimed-addressed review thread"
            discussion_label = "Full thread discussion (chronological, includes the implementation-agent addressed claim and rationale):"

        lines = [f"### {heading}: {thread.thread_id}"]
        scoped_candidates = tuple(candidate for candidate in candidates if candidate.thread_id == thread.thread_id and candidate.blocker_id)
        if not scoped_candidates and thread.blocker_ids:
            lines.append(f"Canonical blocker identity: {', '.join(thread.blocker_ids)}")
        if not scoped_candidates and thread.category:
            lines.append(f"Finding category: {thread.category}")
        if not scoped_candidates and thread.authoritative_boundary:
            lines.append(f"Authoritative production boundary: {thread.authoritative_boundary}")
        if not scoped_candidates and thread.concern_ids:
            lines.append(f"Owned concrete concern IDs: {', '.join(thread.concern_ids)}")
        if scoped_candidates:
            for candidate in scoped_candidates:
                lines.extend(
                    [
                        f"Canonical blocker identity: {candidate.blocker_id}",
                        f"Finding category: {candidate.category}",
                        f"Authoritative production boundary: {candidate.authoritative_boundary}",
                        f"Accepted original correction scope: {candidate.accepted_scope_description}",
                        f"Owned concrete concern IDs: {', '.join(candidate.owned_concern_ids)}",
                    ]
                )
        lines.extend(
            [
                f"Original review finding (thread root, author: {thread.root_author_login or 'unknown'}):",
                thread.original_finding or "(empty)",
                "",
                discussion_label,
                thread.discussion or "(empty)",
            ]
        )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _find_claimed_thread(claimed: Sequence[ClaimedReviewThread], thread_id: str) -> Optional[ClaimedReviewThread]:
    for thread in claimed:
        if thread.thread_id == thread_id:
            return thread
    return None


def resolve_addressed_review_threads(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    validated_head_sha: str,
    claimed: Sequence[ClaimedReviewThread],
    dispositions: Sequence[ReviewThreadDisposition],
    stale_registry: Optional[StaleReviewThreadRegistry] = None,
    *,
    ledger: Optional[Any] = None,
    api_origin: str = "https://api.github.com",
    base_sha: str = "",
    requirement_manifest_revision: str = "",
    review_attempt_id: str = "",
    expected_ledger_revision: Optional[int] = None,
    known_absent_apis: tuple[str, ...] = (),
    new_effect_authorizer: Optional[Callable[[], str]] = None,
) -> Any:
    """Resolve every thread the validator confirmed ADDRESSED, fail-closed.

    Implements REQ-001 through REQ-010: resolution requires an exact,
    well-formed ADDRESSED disposition for a thread that was actually claimed
    for this run, evaluated against its authenticated canonical blocker scope
    and boundary, durably persisted in the canonical blocker ledger before
    executing GitHub mutations, with compound root gating and CAS/staleness
    fencing.

    Returns the complete per-thread closure report.  The report remains iterable
    over confirmed thread IDs for compatibility with rollback/publication code.
    """
    from .pr_blocker_closure import (
        ClosureExecutionResult,
        ThreadClosureOutcome,
        adjudicate_claimed_thread_closures,
        execute_durable_thread_closures,
        extract_closure_candidates,
    )
    from .util.github_request_outcome import normalize_api_origin

    snapshot = None
    if ledger is not None:
        try:
            snapshot = ledger.get_snapshot(normalize_api_origin(api_origin), repo_name, pr_number, require_retained_state=True)
        except Exception as exc:
            logger.error(f"Could not load canonical blocker ledger snapshot: {exc}")

    candidates = extract_closure_candidates(
        claimed,
        snapshot=snapshot,
        api_origin=api_origin,
        repository=repo_name,
        pr_number=pr_number,
        reviewed_head_sha=validated_head_sha,
        reviewed_base_sha=base_sha,
        requirement_manifest_revision=requirement_manifest_revision,
        review_attempt_id=review_attempt_id,
        known_absent_apis=known_absent_apis,
    )

    evaluations = adjudicate_claimed_thread_closures(candidates, dispositions, snapshot=snapshot)

    disposition_digests = {disposition.thread_id: disposition.discussion_evidence_digest for disposition in dispositions}
    closure_claims = tuple(
        replace(
            thread,
            discussion_evidence_digest=disposition_digests.get(thread.thread_id, ""),
        )
        for thread in claimed
    )
    addressed_thread_ids = {disposition.thread_id for disposition in dispositions if disposition.status == "ADDRESSED"}
    if addressed_thread_ids:
        exec_result = execute_durable_thread_closures(
            github_client=github_client,
            repo_name=repo_name,
            pr_number=pr_number,
            validated_head_sha=validated_head_sha,
            evaluations=evaluations,
            ledger=ledger,
            api_origin=api_origin,
            stale_registry=stale_registry,
            expected_ledger_revision=expected_ledger_revision,
            claimed_threads=closure_claims,
            new_effect_authorizer=new_effect_authorizer,
        )
    else:
        exec_result = ClosureExecutionResult(
            unresolved_thread_ids=tuple(dict.fromkeys(thread.thread_id for thread in claimed)),
        )

    outcomes: list[ThreadClosureOutcome] = []
    returned_disposition_ids = {disposition.thread_id for disposition in dispositions}
    for thread in claimed:
        owned = tuple(e for e in evaluations if e.thread_id == thread.thread_id)
        decisions = tuple(dict.fromkeys(e.effective_status for e in owned))
        decision = "MISSING" if thread.thread_id not in returned_disposition_ids else decisions[0] if len(decisions) == 1 else "INCONCLUSIVE"
        accepted_ids = {e.thread_id for e in exec_result.accepted_closures}
        accepted = bool(owned) and all(e.is_accepted for e in owned) and thread.thread_id in accepted_ids
        completed = thread.thread_id in exec_result.resolved_thread_ids
        thread_errors = [error for error in exec_result.errors if error.startswith(f"{thread.thread_id}|")]
        phase = "complete" if completed else "disposition"
        reason = "Thread resolution confirmed"
        cleanup_warning = None
        if thread_errors:
            _, phase, reason = thread_errors[-1].split("|", 2)
            cleanup = next((error.split("|", 2)[2] for error in thread_errors if "|marker-cleanup|" in error), None)
            cleanup_warning = cleanup
        elif not owned:
            reason = "No valid disposition was returned for the selected thread"
        elif not accepted:
            rejected = next((e for e in owned if not e.is_accepted), owned[0])
            phase = "independent-decision"
            reason = rejected.rejection_reason or rejected.rationale or f"Independent disposition is {rejected.effective_status}"
        elif not completed:
            phase = "effect-confirmation"
            reason = exec_result.errors[-1] if exec_result.errors else "GitHub resolution was not confirmed"

        outcomes.append(
            ThreadClosureOutcome(
                repository=repo_name,
                pr_number=pr_number,
                thread_id=thread.thread_id,
                evaluated_head_sha=validated_head_sha,
                review_attempt_id=owned[0].candidate.review_attempt_id if owned else review_attempt_id,
                root_comment_database_id=thread.root_comment_database_id,
                blocker_ids=tuple(dict.fromkeys(e.evaluated_blocker_id for e in owned if e.evaluated_blocker_id)),
                decision=decision,
                acceptance_state="CONFIRMED" if accepted else "NOT_ACCEPTED",
                effect_state="CONFIRMED" if completed else "NOT_ATTEMPTED" if not accepted else "UNCONFIRMED",
                phase=phase,
                reason=reason,
                cleanup_warning=cleanup_warning,
            )
        )
    return ClosureExecutionResult(
        accepted_closures=exec_result.accepted_closures,
        resolved_thread_ids=exec_result.resolved_thread_ids,
        unresolved_thread_ids=tuple(outcome.thread_id for outcome in outcomes if not outcome.completed),
        persisted_blocker_transitions=exec_result.persisted_blocker_transitions,
        errors=exec_result.errors,
        thread_outcomes=tuple(outcomes),
    )


def reopen_review_threads_after_publication_failure(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    claimed: Sequence[ClaimedReviewThread],
    resolved_thread_ids: Sequence[str],
    registry: Optional[StaleReviewThreadRegistry] = None,
) -> List[str]:
    """Serialize publication rollback; the ordinary caller owns the whole cycle.

    The PR orchestrator holds this reentrant lock through closure and review
    publication, so its required rollback cannot lose ownership in between.
    Standalone contending callers receive no confirmed IDs and must retry.
    """
    try:
        with closure_receipt_lock(repo_name, pr_number):
            try:
                with controller_authority_scope(github_client, repo_name) as author_set:
                    return _reopen_review_threads_after_publication_failure(github_client, repo_name, pr_number, claimed, resolved_thread_ids, registry, author_set=author_set)
            except ControllerIdentityHistoryError as exc:
                # The publication already failed. Retain a local recovery
                # obligation under the same lock even if proof is unavailable.
                rollback_registry = registry or StaleReviewThreadRegistry()
                try:
                    retained = set(rollback_registry.pending_for_pr(repo_name, pr_number)) | set(rollback_registry.marker_cleanup_pending_for_pr(repo_name, pr_number)) | set(rollback_registry.rollback_transitions_for_pr(repo_name, pr_number))
                    for thread_id in resolved_thread_ids:
                        if thread_id in retained:
                            continue
                        claimed_thread = _find_claimed_thread(claimed, thread_id)
                        root_id = claimed_thread.root_comment_database_id if claimed_thread is not None else None
                        rollback_registry.record_rollback_transition(repo_name, pr_number, thread_id, root_id)
                except Exception as persist_exc:
                    logger.error(f"Could not retain publication rollback after unavailable controller authority for {repo_name}#{pr_number}: {persist_exc}")
                logger.warning(f"Publication-failure rollback is deferred for {repo_name}#{pr_number}: {exc}")
                return []
    except (LockAcquisitionTimeout, OSError) as exc:
        logger.warning(f"Publication-failure rollback is deferred for {repo_name}#{pr_number}: {exc}")
        return []


def _reopen_review_threads_after_publication_failure(
    github_client: Any,
    repo_name: str,
    pr_number: int,
    claimed: Sequence[ClaimedReviewThread],
    resolved_thread_ids: Sequence[str],
    registry: Optional[StaleReviewThreadRegistry] = None,
    *,
    author_set: ControllerAuthorSet,
) -> List[str]:
    """Reopen threads resolved by a verdict that failed durable publication.

    A durable rollback transition is recorded before each mutation. If the
    immediate rollback cannot be confirmed, the normal startup reconciliation
    path will retry it on later processing cycles.
    """
    rollback_registry = registry or StaleReviewThreadRegistry()
    reopened: List[str] = []
    for thread_id in resolved_thread_ids:
        claimed_thread = _find_claimed_thread(claimed, thread_id)
        root_comment_database_id = claimed_thread.root_comment_database_id if claimed_thread is not None else None
        operation_key = ""
        already_unresolved = False
        if root_comment_database_id is not None:
            try:
                observation = observe_closure_receipt(github_client, repo_name, pr_number, thread_id, root_comment_database_id)
                already_unresolved = not observation.thread.is_resolved
                if observation.receipt is not None:
                    operation_key = observation.receipt.operation_key
                    if observation.receipt.phase == "ROLLED_BACK" and not already_unresolved:
                        # This operation's rollback is already settled. An old
                        # callback cannot undo a later independent resolution.
                        logger.info(f"Publication rollback for thread {thread_id} on PR #{pr_number} was already completed")
                        continue
                    if not already_unresolved:
                        put_receipt(github_client, observation, replace(observation.receipt, phase="ROLLBACK_REQUIRED"))
            except Exception as exc:
                logger.error(f"Could not retain publication-failure rollback in the receipt for thread {thread_id} on PR #{pr_number}: {exc}")
        try:
            rollback_registry.record_rollback_transition(
                repo_name,
                pr_number,
                thread_id,
                root_comment_database_id,
                receipt_operation_key=operation_key,
            )
        except Exception as exc:
            logger.error(f"Could not durably prepare publication-failure rollback for thread {thread_id} on PR #{pr_number}: {exc}")

        last_exc: Optional[Exception] = None
        if already_unresolved:
            assert_controller_authority(github_client, repo_name, author_set)
            reopened.append(thread_id)
        else:
            for attempt in range(1, UNRESOLVE_ROLLBACK_MAX_ATTEMPTS + 1):
                try:
                    assert_controller_authority(github_client, repo_name, author_set)
                    github_client.unresolve_review_thread(thread_id)
                    assert_controller_authority(github_client, repo_name, author_set)
                    last_exc = None
                    reopened.append(thread_id)
                    break
                except Exception as exc:
                    last_exc = exc
                    logger.error(f"Attempt {attempt}/{UNRESOLVE_ROLLBACK_MAX_ATTEMPTS} to reopen thread {thread_id} after review publication failure on PR #{pr_number} failed: {exc}")

        if last_exc is not None:
            try:
                rollback_registry.record(repo_name, pr_number, thread_id)
            except Exception as persist_exc:
                logger.error(f"Could not persist publication-failure rollback for thread {thread_id} on PR #{pr_number}: {persist_exc}")
            continue

        if root_comment_database_id is not None:
            try:
                _finish_rollback_markers(github_client, repo_name, pr_number, thread_id, root_comment_database_id, author_set=author_set)
            except Exception as exc:
                logger.error(f"Reopened thread {thread_id} on PR #{pr_number} but could not finish its receipt: {exc}")
                try:
                    rollback_registry.record_marker_cleanup(repo_name, pr_number, thread_id, root_comment_database_id, receipt_operation_key=operation_key)
                except Exception as persist_exc:
                    logger.error(f"Could not persist receipt cleanup after publication-failure rollback of thread {thread_id}: {persist_exc}")
                continue
        try:
            assert_controller_authority(github_client, repo_name, author_set)
            rollback_registry.clear(repo_name, thread_id)
        except Exception as exc:
            # GitHub already confirms the thread is unresolved. Keeping the
            # transition merely causes fail-closed reconciliation next cycle.
            logger.error(f"Reopened thread {thread_id} on PR #{pr_number} but could not retire its rollback transition: {exc}")
    assert_controller_authority(github_client, repo_name, author_set)
    return reopened
