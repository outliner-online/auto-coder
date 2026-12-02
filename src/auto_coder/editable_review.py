"""Source-bound PR reviewer edits and existing durable correction publication.

Reviewer edits can become a correction candidate only with a validated blocker
against explicit Requirements at the admitted input commit. The controller
retains that evidence through the established publication path; a later
independent review owns the new commit's verdict.
"""

from __future__ import annotations

import contextvars
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, Optional

from .checkout_lock import worktree_registry_lock
from .local_review_repair import (
    LocalReviewRepairOutcome,
    LocalReviewRepairRecord,
    LocalReviewRepairRequest,
    LocalReviewRepairStore,
    _resume_publication,
    execute_local_review_repair,
    get_origin_push_url,
    local_review_repair_db_path,
    review_correction_basis_refusal,
)
from .review_correction_policy import ReviewCorrectionBasis, validate_review_correction_basis_json
from .review_supersession import ReviewSupersessionTarget, reconcile_review_supersession
from .worktree_utils import (
    WorkspaceFileState,
    WorkspaceHandoffError,
    bind_existing_local_workspace,
    capture_workspace_source_files,
    sync_worktree_changes_back,
)

if TYPE_CHECKING:
    from .controller_git_identity import ControllerGitIdentity
    from .validation_runners import DynamicCheckExecution

REVIEW_OUTPUT_PREFIX = "review-output:"
PublicationAuthorityCheck = Callable[[str, str], bool]
CorrectionBasisCheck = Callable[[str], bool]


@dataclass(frozen=True)
class ReviewWorkspaceSnapshot:
    """The clean exact-head source state admitted to one reviewer."""

    root: Path
    head_sha: str
    files: tuple[WorkspaceFileState, ...]
    origin_push_url: str


class ReviewChangesProduced(RuntimeError):
    """A successful review turn changed source and cannot certify its old head."""

    def __init__(self, snapshot: ReviewWorkspaceSnapshot, correction_basis: Optional[ReviewCorrectionBasis] = None, refusal_reason: str = "") -> None:
        self.snapshot = snapshot
        self.dynamic_check_execution: Optional[DynamicCheckExecution] = None
        self.correction_basis = correction_basis
        self.refusal_reason = refusal_reason
        super().__init__("Reviewer changed source; a validated pre-edit blocker is required before publication")


_CURRENT_REVIEW_WORKSPACE: contextvars.ContextVar[Optional[ReviewWorkspaceSnapshot]] = contextvars.ContextVar("editable_pr_review_workspace", default=None)


def _verify_review_head(root: Path, expected_head: str) -> None:
    observed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True)
    if observed.returncode != 0 or observed.stdout.strip().lower() != expected_head.lower():
        raise WorkspaceHandoffError("review workspace HEAD changed or is unavailable")


def capture_review_workspace(execution_cwd: str, expected_head: str) -> ReviewWorkspaceSnapshot:
    """Capture the source baseline before any reviewer or dynamic test runs."""
    root = Path(execution_cwd).resolve()
    _verify_review_head(root, expected_head)
    clean = subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=root, capture_output=True)
    if clean.returncode != 0:
        raise WorkspaceHandoffError("review workspace must start from a clean committed source tree")
    files = capture_workspace_source_files(root)
    tracked = subprocess.run(["git", "ls-files", "-z", "--cached"], cwd=root, capture_output=True)
    if tracked.returncode != 0:
        raise WorkspaceHandoffError("review source inventory is unavailable")
    tracked_names = {part.decode("utf-8", errors="surrogateescape") for part in tracked.stdout.split(b"\0") if part}
    if any(state.relative_path not in tracked_names for state in files):
        raise WorkspaceHandoffError("review workspace contains uncommitted source before reviewer entry")
    _verify_review_head(root, expected_head)
    return ReviewWorkspaceSnapshot(root, expected_head, files, get_origin_push_url(root))


def _verify_review_snapshot(snapshot: ReviewWorkspaceSnapshot) -> None:
    _verify_review_head(snapshot.root, snapshot.head_sha)
    if get_origin_push_url(snapshot.root) != snapshot.origin_push_url:
        raise WorkspaceHandoffError("review workspace origin push destination changed")


def review_workspace_changed(snapshot: ReviewWorkspaceSnapshot) -> bool:
    """Detect source content, deletion, addition, mode or symlink changes."""
    _verify_review_snapshot(snapshot)
    preserved = tuple(state.relative_path for state in snapshot.files)
    return capture_workspace_source_files(snapshot.root, preserved) != snapshot.files


@contextmanager
def bind_editable_review(snapshot: ReviewWorkspaceSnapshot) -> Iterator[None]:
    """Bind a guard to exactly one controller-owned review workspace."""
    token = _CURRENT_REVIEW_WORKSPACE.set(snapshot)
    try:
        yield
    finally:
        _CURRENT_REVIEW_WORKSPACE.reset(token)


def editable_review_active() -> bool:
    """Return whether a source-bound editable PR review is active."""
    return _CURRENT_REVIEW_WORKSPACE.get() is not None


def assert_review_workspace_unchanged(correction_basis: Optional[ReviewCorrectionBasis] = None, refusal_reason: str = "") -> None:
    """Stop verdict consumption as soon as a successful turn produces edits."""
    snapshot = _CURRENT_REVIEW_WORKSPACE.get()
    if snapshot is not None and review_workspace_changed(snapshot):
        raise ReviewChangesProduced(snapshot, correction_basis, refusal_reason)


def publish_review_changes(
    snapshot: ReviewWorkspaceSnapshot,
    *,
    repository: str,
    pr_number: int,
    head_repository: str,
    head_ref: str,
    review_identity: str,
    correction_basis: Optional[ReviewCorrectionBasis] = None,
    refusal_reason: str = "",
    authority_check: Optional[PublicationAuthorityCheck] = None,
    correction_basis_check: Optional[CorrectionBasisCheck] = None,
    store: Optional[LocalReviewRepairStore] = None,
    commit_identity_provider: Optional[Callable[[], ControllerGitIdentity]] = None,
) -> LocalReviewRepairOutcome:
    """Copy settled reviewer edits into the existing fenced correction publisher.

    The review output identity deduplicates only the publication record. It is
    not a finding identity and grants no repair-allowance or merge authority.
    """
    if not review_identity:
        raise ValueError("review publication requires the originating review identity")
    if not review_workspace_changed(snapshot):
        return LocalReviewRepairOutcome("completed_no_change", "reviewer produced no source changes")
    basis_json = correction_basis.to_json() if correction_basis is not None else ""
    basis_error = refusal_reason or validate_review_correction_basis_json(basis_json, snapshot.head_sha)
    if basis_error:
        return LocalReviewRepairOutcome("not_started", f"reviewer correction refused: {basis_error}")
    preserved = tuple(state.relative_path for state in snapshot.files)
    selected_files = capture_workspace_source_files(snapshot.root, preserved)
    request = LocalReviewRepairRequest(repository, pr_number, head_repository, head_ref, snapshot.head_sha, (f"{REVIEW_OUTPUT_PREFIX}{review_identity}",), "", expected_push_url=snapshot.origin_push_url, review_correction_basis_json=basis_json)

    def authorized() -> bool:
        _verify_review_snapshot(snapshot)
        return (authority_check is None or authority_check(request.head_sha, request.head_ref)) and (correction_basis_check is None or correction_basis_check(basis_json))

    def copy_result(_request: LocalReviewRepairRequest, destination: str) -> str:
        _verify_review_snapshot(snapshot)
        if capture_workspace_source_files(snapshot.root, preserved) != selected_files:
            raise WorkspaceHandoffError("reviewer source changed before publication capture")
        with bind_existing_local_workspace(snapshot.root, Path(destination)) as binding:
            sync_worktree_changes_back(snapshot.root, destination, binding)
        if capture_workspace_source_files(snapshot.root, preserved) != selected_files:
            raise WorkspaceHandoffError("reviewer source changed during publication capture")
        return "ACTION_SUMMARY: retained settled PR reviewer source changes"

    return execute_local_review_repair(
        request,
        store=store,
        executor=copy_result,
        provider_entry_authorizer=authorized,
        publication_authorizer=authorized,
        allow_commit_repair=False,
        resume_other_attempts=False,
        root=snapshot.root,
        commit_identity_provider=commit_identity_provider,
    )


def _resume_pending_review_publication(
    *,
    repository: str,
    pr_number: int,
    root: str | Callable[[], str],
    authority_check: Optional[PublicationAuthorityCheck] = None,
    correction_basis_check: Optional[CorrectionBasisCheck] = None,
    store: Optional[LocalReviewRepairStore] = None,
    current_target: Optional[Callable[[], ReviewSupersessionTarget]] = None,
    commit_identity_provider: Optional[Callable[[], ControllerGitIdentity]] = None,
) -> Optional[LocalReviewRepairOutcome]:
    """Recover retained reviewer output before admitting another reviewer.

    Definitely-not-started publication owns no committed candidate. Such a
    refusal is neither success nor recovery work, and cannot wedge a later head.
    """
    store = store or LocalReviewRepairStore(local_review_repair_db_path(repository))
    lookup = LocalReviewRepairRequest(repository, pr_number, repository, "", "", (), "")
    record = store.get_unfinished(lookup, feedback_prefix=REVIEW_OUTPUT_PREFIX)
    if record is None:
        return None
    request = LocalReviewRepairRequest(repository, pr_number, repository, record.head_ref, record.head_sha, record.feedback_identities, "", expected_push_url=record.expected_push_url, review_correction_basis_json=record.review_correction_basis_json)

    def authorized(head_sha: str, head_ref: str) -> bool:
        return (authority_check is None or authority_check(head_sha, head_ref)) and (correction_basis_check is None or correction_basis_check(record.review_correction_basis_json))

    if record.phase == "indeterminate":
        repository_root = Path(root() if callable(root) else root).resolve()
        if commit_identity_provider is not None:
            from .review_publication_recovery import recover_current_head_review

            recovered = recover_current_head_review(
                request,
                store,
                record,
                repository_root,
                current_target=current_target,
                authority_check=None if authority_check is None else authorized,
                commit_identity_provider=commit_identity_provider,
            )
            if recovered is not None:
                return recovered
        return reconcile_review_supersession(request, store, record, repository_root, current_target)
    if record.phase != "publication_pending":
        return LocalReviewRepairOutcome(record.phase, f"reviewer publication is {record.phase}; retained output requires reconciliation", executed=True)
    return _resume_publication(
        request,
        store,
        record,
        Path(root() if callable(root) else root).resolve(),
        publication_authorizer=None if authority_check is None and correction_basis_check is None else lambda: authorized(record.head_sha, record.head_ref),
    )


def resume_pending_review_publication(
    *,
    repository: str,
    pr_number: int,
    root: str | Callable[[], str],
    authority_check: Optional[PublicationAuthorityCheck] = None,
    correction_basis_check: Optional[CorrectionBasisCheck] = None,
    store: Optional[LocalReviewRepairStore] = None,
    current_target: Optional[Callable[[], ReviewSupersessionTarget]] = None,
    commit_identity_provider: Optional[Callable[[], ControllerGitIdentity]] = None,
) -> Optional[LocalReviewRepairOutcome]:
    """Resume exactly one owned publication, with no concurrent commit or push."""
    store = store or LocalReviewRepairStore(local_review_repair_db_path(repository))

    def resume() -> Optional[LocalReviewRepairOutcome]:
        return _resume_pending_review_publication(
            repository=repository,
            pr_number=pr_number,
            root=root,
            authority_check=authority_check,
            correction_basis_check=correction_basis_check,
            store=store,
            current_target=current_target,
            commit_identity_provider=commit_identity_provider,
        )

    if commit_identity_provider is None:
        return resume()
    from .review_publication_recovery import review_publication_lock

    with review_publication_lock(store, pr_number) as acquired:
        if not acquired:
            return LocalReviewRepairOutcome("indeterminate", "reviewer publication recovery is owned by another evaluator", executed=True)
        return resume()


def published_review_correction_for_head(
    *,
    repository: str,
    pr_number: int,
    head_ref: str,
    head_sha: str,
    root: str | Callable[[], str],
    store: Optional[LocalReviewRepairStore] = None,
) -> Optional[LocalReviewRepairRecord]:
    """Observe published reviewer output in the candidate's lineage, without approving it."""
    if not head_ref or not head_sha:
        return None
    store = store or LocalReviewRepairStore(local_review_repair_db_path(repository))
    request = LocalReviewRepairRequest(repository, pr_number, repository, head_ref, head_sha, (), "")
    record = store.get_awaiting_review_validation(request)
    if record is None or not record.result_sha or record.result_sha == record.head_sha or review_correction_basis_refusal(record):
        return None
    if record.result_sha != head_sha:
        repository_root = Path(root() if callable(root) else root).resolve()
        # Formatting may advance the published candidate. Admit that descendant
        # only from positive Git ancestry in the explicitly selected checkout.
        with worktree_registry_lock(str(repository_root)):
            objects = subprocess.run(
                ["git", "cat-file", "-e", f"{head_sha}^{{commit}}"],
                cwd=repository_root,
                capture_output=True,
                timeout=30,
            )
            if objects.returncode != 0:
                fetched = subprocess.run(
                    ["git", "fetch", "--no-write-fetch-head", "--no-auto-maintenance", "origin", f"pull/{pr_number}/head"],
                    cwd=repository_root,
                    capture_output=True,
                    timeout=60,
                )
                if fetched.returncode != 0:
                    raise RuntimeError("Published reviewer correction ancestry could not be fetched")
            ancestry = subprocess.run(
                ["git", "merge-base", "--is-ancestor", record.result_sha, head_sha],
                cwd=repository_root,
                capture_output=True,
                timeout=30,
            )
            if ancestry.returncode == 1:
                return None
            if ancestry.returncode != 0:
                raise RuntimeError("Published reviewer correction ancestry is unavailable")
    # A concurrent recovery must not replace the observed publication record.
    return record if store.get(request, record.attempt_id) == record else None
