"""Bind reviewer evidence to the original PR head and reconcile legacy records."""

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
    local_review_repair_db_path,
    observe_retained_publication,
    review_correction_basis_refusal,
)
from .review_correction_policy import ReviewCorrectionBasis
from .worktree_utils import (
    WorkspaceFileState,
    WorkspaceHandoffError,
    capture_workspace_source_files,
)

if TYPE_CHECKING:
    from .adversarial_validator import AdversarialValidationResult
    from .pr_review_execution import ReviewExecutionResult
    from .validation_runners import DynamicCheckExecution

REVIEW_OUTPUT_PREFIX = "review-output:"


@dataclass(frozen=True)
class ReviewWorkspaceSnapshot:
    """The clean exact-head source state admitted to one reviewer."""

    root: Path
    head_sha: str
    files: tuple[WorkspaceFileState, ...]
    root_identity: tuple[int, int] | None = None


class ReviewChangesProduced(RuntimeError):
    """A successful review turn changed source and cannot certify its old head."""

    def __init__(self, snapshot: ReviewWorkspaceSnapshot, correction_basis: Optional[ReviewCorrectionBasis] = None, refusal_reason: str = "") -> None:
        self.snapshot = snapshot
        self.dynamic_check_execution: Optional[DynamicCheckExecution] = None
        self.correction_basis = correction_basis
        self.ordinary_blockers: Optional[AdversarialValidationResult] = None
        self.strong_findings: Optional[ReviewExecutionResult] = None
        self.refusal_reason = refusal_reason
        super().__init__("Reviewer changed the disposable worktree; only demonstrated input-head blockers can be reported")


_CURRENT_REVIEW_WORKSPACE: contextvars.ContextVar[Optional[ReviewWorkspaceSnapshot]] = contextvars.ContextVar("editable_pr_review_workspace", default=None)


def _verify_review_head(root: Path, expected_head: str) -> None:
    observed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True)
    if observed.returncode != 0 or observed.stdout.strip().lower() != expected_head.lower():
        raise WorkspaceHandoffError("review workspace HEAD changed or is unavailable")


def _review_index_changed(root: Path, head_sha: str) -> bool:
    difference = subprocess.run(["git", "diff", "--quiet", "--cached", head_sha, "--"], cwd=root, capture_output=True)
    if difference.returncode not in {0, 1}:
        raise WorkspaceHandoffError("review workspace index is unavailable")
    return difference.returncode == 1


def capture_review_workspace(execution_cwd: str, expected_head: str) -> ReviewWorkspaceSnapshot:
    """Capture the source baseline before any reviewer or dynamic test runs."""
    root = Path(execution_cwd).resolve()
    root_stat = root.stat()
    root_identity = (root_stat.st_dev, root_stat.st_ino)
    _verify_review_head(root, expected_head)
    clean = subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=root, capture_output=True)
    if clean.returncode != 0 or _review_index_changed(root, expected_head):
        raise WorkspaceHandoffError("review workspace must start from a clean committed source tree")
    files = capture_workspace_source_files(root)
    tracked = subprocess.run(["git", "ls-files", "-z", "--cached"], cwd=root, capture_output=True)
    if tracked.returncode != 0:
        raise WorkspaceHandoffError("review source inventory is unavailable")
    tracked_names = {part.decode("utf-8", errors="surrogateescape") for part in tracked.stdout.split(b"\0") if part}
    if any(state.relative_path not in tracked_names for state in files):
        raise WorkspaceHandoffError("review workspace contains uncommitted source before reviewer entry")
    _verify_review_head(root, expected_head)
    final_stat = root.stat()
    if (final_stat.st_dev, final_stat.st_ino) != root_identity:
        raise WorkspaceHandoffError("review workspace identity changed during source capture")
    return ReviewWorkspaceSnapshot(root, expected_head, files, root_identity)


def review_workspace_changed(snapshot: ReviewWorkspaceSnapshot) -> bool:
    """Detect source content, deletion, addition, mode or symlink changes."""
    _verify_review_head(snapshot.root, snapshot.head_sha)
    if _review_index_changed(snapshot.root, snapshot.head_sha):
        return True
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


def require_review_workspace_binding(root: Path, expected_head: str) -> ReviewWorkspaceSnapshot:
    """Require the controller's captured live root before environment preparation."""
    snapshot = _CURRENT_REVIEW_WORKSPACE.get()
    if snapshot is None:
        raise WorkspaceHandoffError("native test preparation requires a bound review workspace")
    if root.resolve() != snapshot.root or not expected_head or expected_head.lower() != snapshot.head_sha.lower():
        raise WorkspaceHandoffError("native test preparation does not match the bound review root and HEAD")
    try:
        current = root.stat()
    except OSError as exc:
        raise WorkspaceHandoffError("bound review workspace identity is unavailable") from exc
    if snapshot.root_identity is None or (current.st_dev, current.st_ino) != snapshot.root_identity:
        raise WorkspaceHandoffError("bound review workspace identity is missing or changed")
    return snapshot


def assert_review_workspace_unchanged(correction_basis: Optional[ReviewCorrectionBasis] = None, refusal_reason: str = "") -> None:
    """Stop verdict consumption as soon as a successful turn produces edits."""
    snapshot = _CURRENT_REVIEW_WORKSPACE.get()
    if snapshot is not None and review_workspace_changed(snapshot):
        raise ReviewChangesProduced(snapshot, correction_basis, refusal_reason)


def resume_pending_review_publication(
    *,
    repository: str,
    pr_number: int,
    root: str | Callable[[], str],
    store: Optional[LocalReviewRepairStore] = None,
) -> Optional[LocalReviewRepairOutcome]:
    """Retire an unsent reviewer patch or observe an already-entered legacy push."""
    store = store or LocalReviewRepairStore(local_review_repair_db_path(repository))
    lookup = LocalReviewRepairRequest(repository, pr_number, repository, "", "", (), "")
    record = store.get_unfinished(lookup, feedback_prefix=REVIEW_OUTPUT_PREFIX)
    if record is None:
        return None
    unmarked = record.publication_send_state == "unknown" and record.phase == "indeterminate" and not record.publication_started and not record.result_sha
    if unmarked or (record.publication_send_state == "not_entered" and record.phase in {"publication_pending", "indeterminate"}):
        request = LocalReviewRepairRequest(repository, pr_number, repository, record.head_ref, record.head_sha, record.feedback_identities, "", expected_push_url=record.expected_push_url)
        legacy_root = Path(root() if callable(root) else root).resolve() if unmarked else None
        if store.retire_unsent_review_output(request, record, legacy_root=legacy_root):
            return LocalReviewRepairOutcome("review_output_retired", "Unsent reviewer edits retired; evaluate the current PR head independently")
        return LocalReviewRepairOutcome("indeterminate", "Pre-push evidence is missing or changed; reviewer output requires reconciliation")
    if record.phase == "executing" or not record.result_sha:
        return LocalReviewRepairOutcome("indeterminate", "Legacy reviewer output has no settled candidate for readback")
    observed = observe_retained_publication(lookup, store, record, Path(root() if callable(root) else root).resolve())
    if observed is not None:
        return observed
    return LocalReviewRepairOutcome("publication_pending", f"Legacy reviewer push disposition is {record.publication_send_state}; awaiting candidate readback")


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
