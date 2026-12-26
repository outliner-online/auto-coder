"""Production GitHub adapter for the approval and merge effects of #1937.

This is the single place that turns a real GitHub review/merge HTTP exchange
into one of the terminal (or deferred) outcomes ``MergeOperationStore``
understands. It owns exactly the following per effect: reserve exclusive
execution rights, send at most one mutating request (never a hidden retry,
fallback method, alternate endpoint, or extra diagnostic GET beyond what is
required to check for an already-satisfied approval or to reconcile a
delivery-unknown effect), interpret the response/exception, and record one
correlated terminal outcome or a typed deferral.

Wiring this into ``pr_processor.py``'s normal PR-processing callers or the
pending-work scheduler is explicitly out of scope for this module (Issue
#1938 is adapter-only; production wiring is owned by a later child issue
under #1936). No CI/review-pass judgment, provider repair, or Issue/session
lifecycle mutation happens here either -- see the Non-goals section of
Issue #1938.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Optional

from .logger_config import get_logger
from .merge_operation_state import (
    BlockReason,
    ConfirmationSource,
    EffectName,
    EffectReceipt,
    EffectSenderBinding,
    EffectState,
    MergeOperation,
    MergeOperationIdentity,
    MergeOperationStore,
)
from .util.gh_cache import GitHubClient, get_ghapi_client
from .util.github_request_outcome import DeliveryCertainty, GitHubApiOutcome, GitHubRequestError, GitHubRequestRefused

logger = get_logger(__name__)

# A page-size/limit pair generous enough for any real PR's review history
# while still bounding a runaway paginator (mirrors GitHubClient's own
# COMMENTS_MAX_PAGES-style guard for review listings in gh_cache.py).
REVIEW_LIST_PAGE_SIZE = 100
REVIEW_LIST_MAX_PAGES = 50

# REQ-003: COMMENTED/PENDING reviews never override a principal's last
# decisive verdict.
_DECISIVE_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


class AdapterOutcomeKind(str, Enum):
    """The typed shape of one adapter call's result (REQ-001)."""

    # No execution right was granted: the effect was already not_needed,
    # already confirmed_complete, or otherwise not currently retryable
    # (delivery_unknown/confirmed_rejected awaiting explicit handling, or the
    # operation itself is blocked/superseded/merge_confirmed). No wire call
    # of any kind is made.
    ALREADY_SATISFIED = "already_satisfied"
    CONFIRMED_COMPLETE = "confirmed_complete"
    DEFERRED = "deferred"
    OPERATIONALLY_BLOCKED = "operationally_blocked"
    DEFINITIVE_REJECTION = "definitive_rejection"
    INDETERMINATE = "indeterminate"
    SUPERSEDED = "superseded"
    # A reconcile_* call found the targeted effect was not delivery_unknown;
    # there is nothing to reconcile.
    NO_RECONCILIATION_NEEDED = "no_reconciliation_needed"


@dataclass(frozen=True)
class AdapterResult:
    """One adapter call's typed, correlated result (REQ-001)."""

    kind: AdapterOutcomeKind
    operation: MergeOperation
    http_status: Optional[int] = None
    delivery: str = ""
    reason: str = ""
    retry_at: Optional[float] = None


class MergeOperationAdapterError(RuntimeError):
    """Raised for a caller usage error (e.g. no operation exists yet)."""


@dataclass(frozen=True)
class _ExistingApproval:
    review_id: int
    reviewer_identity: str
    head_sha: str


def _owner_repo(identity: MergeOperationIdentity) -> tuple[str, str]:
    owner, _, repo = identity.repository.partition("/")
    return owner, repo


def _list_all_reviews(api: Any, owner: str, repo: str, pr_number: int) -> list[dict[str, Any]]:
    """Fetch every review page in GitHub's own chronological order (REQ-003).

    Any failure (including a real or local throttle deferral) partway
    through propagates to the caller unchanged: a partial page never counts
    as authoritative evidence that no valid approval exists.
    """
    reviews: list[dict[str, Any]] = []
    page = 1
    while page <= REVIEW_LIST_MAX_PAGES:
        batch = api.pulls.list_reviews(owner, repo, pr_number, per_page=REVIEW_LIST_PAGE_SIZE, page=page)
        if not batch:
            break
        reviews.extend(batch)
        if len(batch) < REVIEW_LIST_PAGE_SIZE:
            break
        page += 1
    else:
        raise MergeOperationAdapterError(f"Review listing for {owner}/{repo}#{pr_number} exceeded {REVIEW_LIST_MAX_PAGES} pages")
    return reviews


def _find_valid_approval(api: Any, owner: str, repo: str, pr_number: int, expected_head_sha: str, reviewer_identity: str) -> Optional[_ExistingApproval]:
    """Return the reviewer's current valid approval, or None (REQ-003/REQ-004).

    Valid means: combining every page in GitHub's own order, this
    principal's *last decisive* review (ignoring COMMENTED/PENDING) is
    APPROVED with ``commit_id`` equal to ``expected_head_sha``. A missing
    principal, a different principal, a different head, or a last decisive
    verdict of CHANGES_REQUESTED/DISMISSED are never approval evidence.
    """
    if not reviewer_identity:
        return None
    reviews = _list_all_reviews(api, owner, repo, pr_number)
    last_decisive: Optional[dict[str, Any]] = None
    for review in reviews:
        user = review.get("user") or {}
        if user.get("login") != reviewer_identity:
            continue
        if review.get("state") not in _DECISIVE_REVIEW_STATES:
            continue
        last_decisive = review
    if last_decisive is None:
        return None
    if last_decisive.get("state") != "APPROVED":
        return None
    if last_decisive.get("commit_id") != expected_head_sha:
        return None
    review_id = last_decisive.get("id")
    if not review_id:
        return None
    return _ExistingApproval(review_id=review_id, reviewer_identity=reviewer_identity, head_sha=expected_head_sha)


def _require_operation(store: MergeOperationStore, identity: MergeOperationIdentity) -> MergeOperation:
    operation = store.get(identity)
    if operation is None:
        raise MergeOperationAdapterError(f"No merge operation exists for {identity.key()}; call MergeOperationStore.get_or_create first")
    return operation


def _resolve(store: MergeOperationStore, identity: MergeOperationIdentity, fallback: MergeOperation) -> MergeOperation:
    return store.get(identity) or fallback


def _record_correlated_completion(
    store: MergeOperationStore,
    identity: MergeOperationIdentity,
    effect_name: EffectName,
    attempt_id: str,
    generation: int,
    receipt: EffectReceipt,
    fallback: MergeOperation,
    *,
    reason: str,
    http_status: Optional[int] = None,
    delivery: str = "",
) -> AdapterResult:
    """Report completion only after exact active-attempt durable readback."""
    recorded = store.record_confirmed_complete(identity, effect_name, attempt_id, generation, receipt)
    current = store.get(identity)
    if recorded and current is not None:
        effect = current.effect(effect_name)
        if current.generation == generation and effect.generation == generation and effect.attempt_id == attempt_id and effect.state is EffectState.CONFIRMED_COMPLETE and effect.receipt == receipt:
            return AdapterResult(
                AdapterOutcomeKind.CONFIRMED_COMPLETE,
                current,
                http_status=http_status,
                delivery=delivery,
                reason=reason,
            )
    return AdapterResult(
        AdapterOutcomeKind.SUPERSEDED,
        current or fallback,
        http_status=http_status,
        delivery=delivery,
        reason="historical_only_settlement",
    )


def observe_required_approval(
    store: MergeOperationStore,
    token: str,
    identity: MergeOperationIdentity,
    reviewer_identity: str,
    *,
    observation_api: Any | None = None,
) -> AdapterResult:
    """Read the current approval gate without rewriting legacy settlement."""
    operation = _require_operation(store, identity)
    owner, repo = _owner_repo(identity)
    api = observation_api or get_ghapi_client(token)
    try:
        existing = _find_valid_approval(
            api,
            owner,
            repo,
            identity.pr_number,
            operation.expected_head_sha,
            reviewer_identity,
        )
    except Exception as exc:  # noqa: BLE001 - incomplete evidence defers
        logger.info("Required approval observation failed for {}: {}", identity.key(), exc)
        return AdapterResult(
            AdapterOutcomeKind.INDETERMINATE,
            operation,
            reason="approval_observation_failed",
        )
    if existing is None:
        return AdapterResult(
            AdapterOutcomeKind.INDETERMINATE,
            operation,
            reason="required_approval_not_observed",
        )
    current = store.get(identity)
    if current is None or current.generation != operation.generation or current.expected_head_sha != operation.expected_head_sha:
        return AdapterResult(
            AdapterOutcomeKind.SUPERSEDED,
            current or operation,
            reason="historical_only_observation",
        )
    return AdapterResult(
        AdapterOutcomeKind.CONFIRMED_COMPLETE,
        current,
        reason="current_approval_observed",
    )


def _record_refusal(store: MergeOperationStore, identity: MergeOperationIdentity, effect_name: EffectName, attempt_id: str, generation: int, exc: GitHubRequestRefused, fallback: MergeOperation) -> AdapterResult:
    """A local admission refusal: definitely not sent (REQ-001/REQ-006)."""
    reason = getattr(exc, "reason", "") or (exc.outcome.message or "refused")
    retry_at = getattr(exc, "retry_at", None)
    operation = store.defer_local(identity, effect_name, attempt_id, generation, is_real_throttle=False, definitely_not_sent=True, retry_after_seconds=0.0, governor_deadline=retry_at, detail=reason)
    resolved = operation or _resolve(store, identity, fallback)
    return AdapterResult(AdapterOutcomeKind.DEFERRED, resolved, delivery="definitely_not_sent", reason=reason, retry_at=resolved.not_before)


def _record_classified_error(store: MergeOperationStore, identity: MergeOperationIdentity, effect_name: EffectName, attempt_id: str, generation: int, exc: GitHubRequestError, fallback: MergeOperation) -> AdapterResult:
    """Classify one received (non-refusal) HTTP outcome into a terminal or deferred result."""
    outcome = exc.outcome
    classification = outcome.classification
    status = outcome.status
    detail = outcome.message or str(exc)

    if classification is GitHubApiOutcome.AUTHENTICATION_FAILURE:
        store.operationally_block(identity, effect_name, attempt_id, generation, BlockReason.AUTHENTICATION, detail=detail)
        return AdapterResult(AdapterOutcomeKind.OPERATIONALLY_BLOCKED, _resolve(store, identity, fallback), http_status=status, delivery="http_response_received", reason="authentication_failure")

    if classification is GitHubApiOutcome.FORBIDDEN:
        store.operationally_block(identity, effect_name, attempt_id, generation, BlockReason.FORBIDDEN, detail=detail)
        return AdapterResult(AdapterOutcomeKind.OPERATIONALLY_BLOCKED, _resolve(store, identity, fallback), http_status=status, delivery="http_response_received", reason="forbidden")

    if classification in (GitHubApiOutcome.PRIMARY_THROTTLED, GitHubApiOutcome.SECONDARY_THROTTLED, GitHubApiOutcome.THROTTLED):
        retry_after = outcome.metadata.retry_after_seconds or 0.0
        operation = store.defer_local(identity, effect_name, attempt_id, generation, is_real_throttle=True, throttle_attempt_id=outcome.context.attempt_id, retry_after_seconds=retry_after, detail=detail)
        resolved = operation or _resolve(store, identity, fallback)
        return AdapterResult(AdapterOutcomeKind.DEFERRED, resolved, http_status=status, delivery="http_response_received", reason=classification.value, retry_at=resolved.not_before)

    if classification is GitHubApiOutcome.TRANSPORT_FAILURE:
        store.record_delivery_unknown(identity, effect_name, attempt_id, generation, detail=detail)
        return AdapterResult(AdapterOutcomeKind.INDETERMINATE, _resolve(store, identity, fallback), http_status=status, delivery=outcome.delivery.value, reason="transport_failure")

    if classification is GitHubApiOutcome.REMOTE_ERROR:
        # REQ-006: a synchronous merge PUT that reports 409 means the
        # expected head no longer matches -- the mutation was rejected
        # (definitely not applied), and the whole operation is stale until a
        # fresh expected head is established via a new get_or_create call.
        if status == 409 and effect_name is EffectName.MERGE:
            store.record_confirmed_unsent(identity, effect_name, attempt_id, generation, detail="expected_head_mismatch")
            store.supersede(identity)
            return AdapterResult(AdapterOutcomeKind.SUPERSEDED, _resolve(store, identity, fallback), http_status=409, delivery="http_response_received", reason="expected_head_mismatch")
        if status is not None and status >= 500:
            # A mutation 5xx never proves the effect was not applied.
            store.record_delivery_unknown(identity, effect_name, attempt_id, generation, detail=detail)
            return AdapterResult(AdapterOutcomeKind.INDETERMINATE, _resolve(store, identity, fallback), http_status=status, delivery="http_response_received", reason="mutation_server_error")
        # 405 (cause-unspecified), 422 without throttle evidence (classify_response
        # already routed real throttle evidence to the branch above), and any
        # other unclassified 4xx are definitive, cause-unspecified rejections:
        # REQ-006 forbids treating any of these as license to try a different
        # method, endpoint, or credential.
        store.record_confirmed_rejected(identity, effect_name, attempt_id, generation, detail=detail)
        return AdapterResult(AdapterOutcomeKind.DEFINITIVE_REJECTION, _resolve(store, identity, fallback), http_status=status, delivery="http_response_received", reason="definitive_rejection")

    # Any residual classification (e.g. REFUSED reaching this branch through
    # a non-governor admission hook) is treated conservatively as a
    # definitely-not-sent local deferral rather than guessed as delivered.
    operation = store.defer_local(identity, effect_name, attempt_id, generation, is_real_throttle=False, definitely_not_sent=outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT, retry_after_seconds=0.0, detail=detail)
    resolved = operation or _resolve(store, identity, fallback)
    return AdapterResult(AdapterOutcomeKind.DEFERRED, resolved, http_status=status, reason=classification.value, retry_at=resolved.not_before)


def _record_unclassified_exception(store: MergeOperationStore, identity: MergeOperationIdentity, effect_name: EffectName, attempt_id: str, generation: int, exc: Exception, fallback: MergeOperation) -> AdapterResult:
    """A raw transport/body-read failure not wrapped as ``GitHubRequestError``.

    The status line may have arrived (e.g. a body-read failure) or nothing
    may have arrived at all; either way, mutation delivery cannot be denied
    (REQ-007), so this is always recorded as delivery_unknown, never guessed
    as unsent.
    """
    store.record_delivery_unknown(identity, effect_name, attempt_id, generation, detail=str(exc)[:500])
    return AdapterResult(AdapterOutcomeKind.INDETERMINATE, _resolve(store, identity, fallback), delivery="indeterminate_after_possible_send", reason="unclassified_exception")


def _dispatch_mutation_failure(store: MergeOperationStore, identity: MergeOperationIdentity, effect_name: EffectName, attempt_id: str, generation: int, exc: Exception, fallback: MergeOperation) -> AdapterResult:
    if isinstance(exc, GitHubRequestRefused):
        return _record_refusal(store, identity, effect_name, attempt_id, generation, exc, fallback)
    if isinstance(exc, GitHubRequestError):
        return _record_classified_error(store, identity, effect_name, attempt_id, generation, exc, fallback)
    return _record_unclassified_exception(store, identity, effect_name, attempt_id, generation, exc, fallback)


def _authorize_new_effect(store: MergeOperationStore, identity: MergeOperationIdentity, effect_name: EffectName, attempt_id: str, generation: int, authorizer: Optional[Callable[[], None]]) -> None:
    if authorizer is None:
        return
    try:
        authorizer()
    except Exception as exc:
        # A refused pre-send check is positive evidence that this attempt was unsent.
        store.record_confirmed_unsent(identity, effect_name, attempt_id, generation, detail=str(exc))
        raise


def attempt_approval(
    store: MergeOperationStore,
    token: str,
    identity: MergeOperationIdentity,
    *,
    sender_binding: EffectSenderBinding | None = None,
    observation_api: Any | None = None,
    new_effect_authorizer: Optional[Callable[[], None]] = None,
    expected_generation: int | None = None,
    expected_head_sha: str | None = None,
) -> AdapterResult:
    """Perform one approval attempt: reserve, check-then-post, record (REQ-002/003/004/005)."""
    operation = _require_operation(store, identity)
    reservation = (
        store.reserve_app_attempt(
            identity,
            EffectName.APPROVAL,
            sender_binding,
            expected_generation=expected_generation,
            expected_head_sha=expected_head_sha,
        )
        if sender_binding is not None
        else store.reserve_attempt(
            identity,
            EffectName.APPROVAL,
            expected_generation=expected_generation,
            expected_head_sha=expected_head_sha,
        )
    )
    if not reservation.granted:
        return AdapterResult(AdapterOutcomeKind.ALREADY_SATISFIED, reservation.operation)

    operation = reservation.operation
    attempt_id, generation = reservation.attempt_id, reservation.generation
    owner, repo = _owner_repo(identity)
    mutation_api = get_ghapi_client(token)
    read_api = observation_api or mutation_api

    try:
        existing = _find_valid_approval(read_api, owner, repo, identity.pr_number, operation.expected_head_sha, operation.reviewer_identity)
    except Exception as exc:  # noqa: BLE001 - classified by _dispatch_mutation_failure
        return _dispatch_mutation_failure(store, identity, EffectName.APPROVAL, attempt_id, generation, exc, operation)

    if existing is not None:
        # REQ-003/REQ-004: a pre-existing valid approval satisfies the
        # effect via state observation without sending a new POST. This is
        # evidence the *goal* is already achieved, not a causal receipt for
        # some earlier lost POST -- recorded with a distinct
        # ConfirmationSource accordingly.
        receipt = EffectReceipt(ConfirmationSource.STATE_OBSERVATION, review_id=str(existing.review_id), reviewer_identity=existing.reviewer_identity, target_head_sha=existing.head_sha)
        return _record_correlated_completion(store, identity, EffectName.APPROVAL, attempt_id, generation, receipt, operation, reason="existing_approval_observed")

    def authorize_correlated_approval() -> None:
        current = _require_operation(store, identity)
        current_effect = current.effect(EffectName.APPROVAL)
        if current.generation != generation or current.expected_head_sha != operation.expected_head_sha or current_effect.generation != generation or current_effect.attempt_id != attempt_id:
            raise RuntimeError("Approval reservation no longer belongs to the active target")
        if new_effect_authorizer is not None:
            new_effect_authorizer()

    _authorize_new_effect(store, identity, EffectName.APPROVAL, attempt_id, generation, authorize_correlated_approval)
    try:
        response = mutation_api.pulls.create_review(owner, repo, identity.pr_number, event="APPROVE", commit_id=operation.expected_head_sha)
    except Exception as exc:  # noqa: BLE001 - classified by _dispatch_mutation_failure
        return _dispatch_mutation_failure(store, identity, EffectName.APPROVAL, attempt_id, generation, exc, operation)

    review_id = response.get("id") if isinstance(response, dict) else None
    state = response.get("state") if isinstance(response, dict) else None
    commit_id = response.get("commit_id") if isinstance(response, dict) else None
    login = (response.get("user") or {}).get("login") if isinstance(response, dict) else None

    expected_reviewer = sender_binding.bot_login if sender_binding is not None else operation.reviewer_identity
    via_app = response.get("performed_via_github_app") if isinstance(response, dict) else None
    via_app_id = via_app.get("id") if isinstance(via_app, dict) else None
    app_matches = sender_binding is None or via_app is None or via_app_id == sender_binding.app_id
    if review_id and state == "APPROVED" and commit_id == operation.expected_head_sha and login == expected_reviewer and app_matches:
        # REQ-005: normal approval success requires a response for the
        # target head with a valid review id/state.
        receipt = EffectReceipt(ConfirmationSource.OWN_RESPONSE, review_id=str(review_id), reviewer_identity=login, target_head_sha=operation.expected_head_sha)
        return _record_correlated_completion(store, identity, EffectName.APPROVAL, attempt_id, generation, receipt, operation, reason="own_response", http_status=200, delivery="http_response_received")

    # An HTTP success whose body is incomplete or contradicts the target
    # (wrong head/state/missing id) is never fabricated into a receipt
    # (REQ-005/AS-006); the request was sent, so this is indeterminate, not
    # unsent.
    store.record_delivery_unknown(identity, EffectName.APPROVAL, attempt_id, generation, detail="incomplete_or_mismatched_review_response")
    return AdapterResult(AdapterOutcomeKind.INDETERMINATE, _resolve(store, identity, operation), http_status=200, delivery="http_response_received", reason="incomplete_or_mismatched_review_response")


def controller_merge_sender(github: GitHubClient, repository: str, *, require_app: bool = False) -> tuple[str, EffectSenderBinding | None]:
    """Select the exact repository credential used for a native REST merge."""
    credential = github._credential_for(repository, {"contents": "write"})
    if not credential.token or credential.repository.casefold() != repository.casefold() or credential.api_origin != "https://api.github.com":
        raise MergeOperationAdapterError("Controller merge credential does not match its repository and API origin")
    if credential.mode == "personal" and not require_app:
        return credential.token, None
    if credential.mode != "app" or credential.app_id is None or credential.installation_id is None:
        raise MergeOperationAdapterError("Controller App mutation credential is unavailable")
    controller = github.get_authenticated_controller_identity(repository)
    if controller.app_id != credential.app_id or not controller.login:
        raise MergeOperationAdapterError("Controller App mutation identity is unavailable")
    if require_app and (dict(credential.permissions).get("contents") != "write" or type(controller.account_id) is not int or controller.account_id <= 0):
        raise MergeOperationAdapterError("Controller App requires verified bot identity and Contents write on the specification repository")
    return credential.token, EffectSenderBinding("controller", credential.api_origin, repository, credential.app_id, credential.installation_id, controller.login, controller.account_id if require_app else None)


def attempt_merge(
    store: MergeOperationStore,
    token: str,
    identity: MergeOperationIdentity,
    *,
    sender_binding: EffectSenderBinding | None = None,
    new_effect_authorizer: Optional[Callable[[], None]] = None,
    attempt_authorizer: Callable[[MergeOperationIdentity, int, str], None] | None = None,
    attempt_scope: str = "",
    expected_generation: int | None = None,
    expected_head_sha: str | None = None,
    require_approval_complete: bool = False,
) -> AdapterResult:
    """Perform one merge attempt: reserve, send, record (REQ-002/005/006/007)."""
    if attempt_scope and attempt_authorizer is None:
        raise MergeOperationAdapterError("A role-bound native merge requires its final attempt authorizer")
    specification = attempt_scope.startswith("specification:")
    if specification and (sender_binding is None or type(sender_binding.bot_account_id) is not int or sender_binding.bot_account_id <= 0):
        raise MergeOperationAdapterError("A specification merge requires a verified Controller App account binding")
    operation = _require_operation(store, identity)
    reservation = (
        store.reserve_app_attempt(
            identity,
            EffectName.MERGE,
            sender_binding,
            attempt_scope=attempt_scope,
            expected_generation=expected_generation,
            expected_head_sha=expected_head_sha,
            require_approval_complete=require_approval_complete,
        )
        if sender_binding is not None
        else store.reserve_attempt(
            identity,
            EffectName.MERGE,
            attempt_scope=attempt_scope,
            expected_generation=expected_generation,
            expected_head_sha=expected_head_sha,
            require_approval_complete=require_approval_complete,
        )
    )
    if not reservation.granted:
        return AdapterResult(AdapterOutcomeKind.ALREADY_SATISFIED, reservation.operation)

    operation = reservation.operation
    attempt_id, generation = reservation.attempt_id, reservation.generation
    owner, repo = _owner_repo(identity)
    api = get_ghapi_client(token)

    def authorize_correlated_merge() -> None:
        current = _require_operation(store, identity)
        current_effect = current.effect(EffectName.MERGE)
        if current.generation != generation or current.expected_head_sha != operation.expected_head_sha or current_effect.generation != generation or current_effect.attempt_id != attempt_id:
            raise RuntimeError("Merge reservation no longer belongs to the active target")
        if require_approval_complete:
            approval = current.effect(EffectName.APPROVAL)
            if approval.state is not EffectState.NOT_NEEDED and not (approval.state is EffectState.CONFIRMED_COMPLETE and approval.generation == generation and approval.receipt is not None and approval.receipt.target_head_sha == current.expected_head_sha):
                raise RuntimeError("Merge approval prerequisite no longer matches the active target")
        if new_effect_authorizer is not None:
            new_effect_authorizer()
        if attempt_authorizer is not None:
            attempt_authorizer(identity, generation, attempt_id)

    _authorize_new_effect(store, identity, EffectName.MERGE, attempt_id, generation, authorize_correlated_merge)
    try:
        response = api.pulls.merge(owner, repo, identity.pr_number, merge_method=operation.merge_method, sha=operation.expected_head_sha)
    except Exception as exc:  # noqa: BLE001 - classified by _dispatch_mutation_failure
        return _dispatch_mutation_failure(store, identity, EffectName.MERGE, attempt_id, generation, exc, operation)

    merged = isinstance(response, dict) and response.get("merged") is True
    merge_commit_sha = response.get("sha") if isinstance(response, dict) else None

    if merged and merge_commit_sha:
        # REQ-005: normal merge success requires HTTP success with
        # merged=true and a non-empty merge commit SHA.
        receipt = EffectReceipt(ConfirmationSource.OWN_RESPONSE, target_head_sha=operation.expected_head_sha, merge_commit_sha=str(merge_commit_sha))
        if specification:
            store.record_merge_response_pending_readback(identity, attempt_id, generation, receipt)
            return AdapterResult(AdapterOutcomeKind.INDETERMINATE, _resolve(store, identity, operation), http_status=200, delivery="http_response_received", reason="awaiting_native_app_readback")
        return _record_correlated_completion(store, identity, EffectName.MERGE, attempt_id, generation, receipt, operation, reason="own_response", http_status=200, delivery="http_response_received")

    # merged=false or a missing SHA in an HTTP-success body is an incomplete
    # success, never a confirmed failure (AS-006): the request was sent.
    store.record_delivery_unknown(identity, EffectName.MERGE, attempt_id, generation, detail="incomplete_merge_response")
    return AdapterResult(AdapterOutcomeKind.INDETERMINATE, _resolve(store, identity, operation), http_status=200, delivery="http_response_received", reason="incomplete_merge_response")


def reconcile_approval(
    store: MergeOperationStore,
    token: str,
    identity: MergeOperationIdentity,
    *,
    reviewer_identity: Optional[str] = None,
    observation_api: Any | None = None,
) -> AdapterResult:
    """Resolve a delivery_unknown approval via a fresh, explicit read-only check (REQ-003/004/007).

    This never sends a new POST. It only ever makes progress in the positive
    direction: a currently observed valid approval for the same
    principal/head satisfies the effect. An unreachable/partial listing, or
    one that shows no valid approval (including one later dismissed),
    changes nothing -- the original mutation's delivery uncertainty is
    preserved rather than guessed at either way.
    """
    operation = _require_operation(store, identity)
    effect = operation.effect(EffectName.APPROVAL)
    if effect.state is not EffectState.DELIVERY_UNKNOWN:
        return AdapterResult(AdapterOutcomeKind.NO_RECONCILIATION_NEEDED, operation)

    owner, repo = _owner_repo(identity)
    api = observation_api or get_ghapi_client(token)
    try:
        existing = _find_valid_approval(
            api,
            owner,
            repo,
            identity.pr_number,
            operation.expected_head_sha,
            reviewer_identity or operation.reviewer_identity,
        )
    except Exception as exc:  # noqa: BLE001 - the reconciliation read itself is inconclusive
        logger.info("Approval reconciliation read failed for {}: {}", identity.key(), exc)
        return AdapterResult(AdapterOutcomeKind.INDETERMINATE, operation, reason="reconciliation_read_failed")

    if existing is None:
        return AdapterResult(AdapterOutcomeKind.INDETERMINATE, operation, reason="no_matching_approval_observed")

    receipt = EffectReceipt(ConfirmationSource.STATE_OBSERVATION, review_id=str(existing.review_id), reviewer_identity=existing.reviewer_identity, target_head_sha=existing.head_sha)
    return _record_correlated_completion(store, identity, EffectName.APPROVAL, effect.attempt_id, effect.generation, receipt, operation, reason="state_observation")


def reconcile_merge(
    store: MergeOperationStore,
    token: str,
    identity: MergeOperationIdentity,
    *,
    observation_api: Any | None = None,
) -> AdapterResult:
    """Resolve a delivery_unknown merge via a fresh, authoritative PR read (REQ-005/007/008).

    Confirms via a fresh ``GET /pulls/{number}``: ``merged=true``, the PR's
    current head still matches the expected head this operation targeted,
    and a non-empty ``merge_commit_sha``. An external actor's merge counts
    equally -- this never claims the merge as this operation's own request.
    A different (later) head that got merged is never treated as this
    operation's success. The squash/rebase merge commit SHA is never
    required to equal the head SHA (that would reject every real squash or
    rebase merge). An open/unmerged/unreadable observation never flips the
    effect back to confirmed_unsent.
    """
    operation = _require_operation(store, identity)
    effect = operation.effect(EffectName.MERGE)
    if effect.state is not EffectState.DELIVERY_UNKNOWN:
        return AdapterResult(AdapterOutcomeKind.NO_RECONCILIATION_NEEDED, operation)

    record = store.get_attempt(identity, EffectName.MERGE, effect.generation, effect.attempt_id)
    if record and record.attempt_scope.startswith("specification:"):
        return AdapterResult(AdapterOutcomeKind.INDETERMINATE, operation, reason="requires_specification_reconciliation")

    owner, repo = _owner_repo(identity)
    api = observation_api or get_ghapi_client(token)
    try:
        pr_info = api.pulls.get(owner, repo, identity.pr_number)
    except Exception as exc:  # noqa: BLE001 - the reconciliation read itself is inconclusive
        logger.info("Merge reconciliation read failed for {}: {}", identity.key(), exc)
        return AdapterResult(AdapterOutcomeKind.INDETERMINATE, operation, reason="reconciliation_read_failed")

    merged = isinstance(pr_info, dict) and pr_info.get("merged") is True
    head_sha = (pr_info.get("head") or {}).get("sha") if isinstance(pr_info, dict) else None
    merge_commit_sha = pr_info.get("merge_commit_sha") if isinstance(pr_info, dict) else None

    if merged and head_sha == operation.expected_head_sha and merge_commit_sha:
        receipt = EffectReceipt(ConfirmationSource.STATE_OBSERVATION, target_head_sha=operation.expected_head_sha, merge_commit_sha=str(merge_commit_sha))
        return _record_correlated_completion(store, identity, EffectName.MERGE, effect.attempt_id, effect.generation, receipt, operation, reason="state_observation")

    return AdapterResult(AdapterOutcomeKind.INDETERMINATE, operation, reason="not_confirmed_by_reconciliation")
