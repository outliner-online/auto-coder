"""Once-per-generation, scoped verification of completed local corrections."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from .adversarial_validator import AdversarialValidationResult, UnverifiedLocalRepair, _extract_thread_dispositions
from .backend_manager import BackendManager, run_llm_prompt
from .durable_repair_allowance import BlockerSettlement, GenerationLifecycleState, RepairAllowanceLedger, RepairAllowanceLedgerSnapshot, ValidationObservation
from .local_review_repair import LocalReviewRepairRequest, LocalReviewRepairStore, local_review_repair_db_path, settle_local_review_repair_validation
from .prompt_loader import render_prompt
from .review_thread_validation import ClaimedReviewThread, render_claimed_review_threads_section
from .security_utils import redact_string
from .util.gh_cache import GitHubClient
from .utils import CommandExecutor, bind_command_execution_cwd, reset_command_execution_cwd


@dataclass(frozen=True)
class VerificationCheckpoint:
    phase: str = ""
    response: str = ""
    published: bool = False
    publication_started: bool = False
    diagnostic_published: bool = False
    attempt: int = 0


@dataclass(frozen=True)
class ScopedFeedbackBinding:
    base_sha: str
    adoption: str
    discussion: str
    canonical_scope: tuple[tuple[str, str], ...]


def _verification_response(result: AdversarialValidationResult, base_sha: str, bindings: dict[str, ScopedFeedbackBinding] | None = None) -> str:
    payload: dict[str, object] = {"summary": result.summary, "dispositions": [asdict(item) for item in result.thread_dispositions], "unverified": [asdict(item) for item in result.unverified_local_repairs]}
    if base_sha:
        payload["base_sha"] = base_sha
    if bindings:
        payload["bindings"] = {identity: asdict(binding) for identity, binding in bindings.items()}
    return json.dumps(payload, sort_keys=True)


MISSING_RESULT = "completed correction has no retained result commit"


def missing_result_report(response: str, identity: str) -> bool:
    """Only the exact diagnostic produced before target selection is retryable."""
    saved = json.loads(response)
    return saved.get("dispositions") == [] and saved.get("unverified") == [asdict(UnverifiedLocalRepair(identity, reason=MISSING_RESULT))]


class LocalRepairVerificationStore:
    """Reserve model entry before invocation and retain the exact report for replay."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS verifications ("
                "generation_id TEXT NOT NULL, head_sha TEXT NOT NULL, phase TEXT NOT NULL, response TEXT NOT NULL DEFAULT '', "
                "published INTEGER NOT NULL DEFAULT 0, publication_started INTEGER NOT NULL DEFAULT 0, "
                "diagnostic_published INTEGER NOT NULL DEFAULT 0, diagnostic_started INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (generation_id, head_sha))"
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(verifications)")}
            if "attempt" not in columns:
                connection.execute("ALTER TABLE verifications ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS verification_history ("
                "generation_id TEXT NOT NULL, head_sha TEXT NOT NULL, attempt INTEGER NOT NULL, "
                "phase TEXT NOT NULL, response TEXT NOT NULL, published INTEGER NOT NULL, "
                "publication_started INTEGER NOT NULL, diagnostic_published INTEGER NOT NULL, "
                "diagnostic_started INTEGER NOT NULL, archived_at REAL NOT NULL, "
                "PRIMARY KEY (generation_id, head_sha, attempt))"
            )

    def claim_closure_readback(self, identity: str) -> bool:
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS scoped_closure_readbacks (identity TEXT PRIMARY KEY)")
            return connection.execute("INSERT OR IGNORE INTO scoped_closure_readbacks VALUES (?)", (identity,)).rowcount == 1

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def claim(self, generation_id: str, head_sha: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute("INSERT OR IGNORE INTO verifications (generation_id, head_sha, phase) VALUES (?, ?, 'executing')", (generation_id, head_sha))
            return cursor.rowcount == 1

    def get(self, generation_id: str, head_sha: str) -> VerificationCheckpoint:
        with self._connect() as connection:
            row = connection.execute("SELECT phase, response, published, publication_started, diagnostic_published, attempt FROM verifications WHERE generation_id=? AND head_sha=?", (generation_id, head_sha)).fetchone()
        return VerificationCheckpoint(str(row[0]), str(row[1]), bool(row[2]), bool(row[3]), bool(row[4]), int(row[5])) if row else VerificationCheckpoint()

    def complete(self, generation_id: str, head_sha: str, result: AdversarialValidationResult, *, base_sha: str = "", bindings: dict[str, ScopedFeedbackBinding] | None = None) -> None:
        payload = _verification_response(result, base_sha, bindings)
        with self._connect() as connection:
            connection.execute("UPDATE verifications SET phase='completed', response=? WHERE generation_id=? AND head_sha=?", (payload, generation_id, head_sha))

    def reclaim_missing_roots(self, generation_id: str, head_sha: str, checkpoint: VerificationCheckpoint) -> bool:
        """Atomically recover a target-acquisition failure before reviewer entry."""
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE verifications SET phase='executing', response='', published=0, publication_started=0, diagnostic_published=0, diagnostic_started=0 " "WHERE generation_id=? AND head_sha=? AND phase='completed' AND response=?",
                (generation_id, head_sha, checkpoint.response),
            )
            return cursor.rowcount == 1

    def retry_failed(self, generation_id: str, head_sha: str, checkpoint: VerificationCheckpoint) -> bool:
        """Archive a confirmed failed report and atomically reserve one explicit retry."""
        if checkpoint.phase != "completed" or not checkpoint.published:
            return False
        payload = json.loads(checkpoint.response)
        if payload.get("dispositions") or not payload.get("unverified"):
            return False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute("SELECT phase, response, published, attempt FROM verifications WHERE generation_id=? AND head_sha=?", (generation_id, head_sha)).fetchone()
            if current != ("completed", checkpoint.response, 1, checkpoint.attempt):
                return False
            connection.execute(
                "INSERT INTO verification_history SELECT generation_id, head_sha, attempt, phase, response, published, " "publication_started, diagnostic_published, diagnostic_started, ? FROM verifications WHERE generation_id=? AND head_sha=?",
                (time.time(), generation_id, head_sha),
            )
            connection.execute(
                "UPDATE verifications SET phase='executing', response='', published=0, publication_started=0, " "diagnostic_published=0, diagnostic_started=0, attempt=attempt+1 WHERE generation_id=? AND head_sha=?",
                (generation_id, head_sha),
            )
            return True

    def mark_published(self, generation_id: str, head_sha: str, expected_response: str, *, diagnostic: bool = False) -> bool:
        column = "diagnostic_published" if diagnostic else "published"
        with self._connect() as connection:
            cursor = connection.execute(f"UPDATE verifications SET {column}=1 WHERE generation_id=? AND head_sha=? AND response=?", (generation_id, head_sha, expected_response))
            return cursor.rowcount == 1

    def reserve_publication(self, generation_id: str, head_sha: str, expected_response: str, *, diagnostic: bool = False) -> bool:
        column = "diagnostic_started" if diagnostic else "publication_started"
        with self._connect() as connection:
            cursor = connection.execute(f"UPDATE verifications SET {column}=1 WHERE generation_id=? AND head_sha=? AND response=? AND {column}=0", (generation_id, head_sha, expected_response))
            return cursor.rowcount == 1


def retained_scoped_feedback(snapshot: RepairAllowanceLedgerSnapshot, head_sha: str) -> dict[str, ScopedFeedbackBinding | None]:
    """Join the exact published checkpoint and settled root dispositions."""
    path = local_review_repair_db_path(snapshot.repository).with_name("local_review_verifications.sqlite3")
    store = LocalRepairVerificationStore(path) if path.is_file() else None
    repairs = None
    request = LocalReviewRepairRequest(snapshot.repository, snapshot.pr_number, snapshot.repository, "", head_sha, (), "")
    verified: dict[str, ScopedFeedbackBinding | None] = {}
    for generation in sorted(snapshot.generations, key=lambda item: item.admission_epoch):
        if generation.owning_identity != "local-review-repair" or generation.lifecycle_state != GenerationLifecycleState.SETTLED:
            continue
        checkpoint = store.get(generation.generation_id, head_sha) if store is not None else VerificationCheckpoint()
        if checkpoint.phase == "completed" and checkpoint.published:
            bindings = json.loads(checkpoint.response).get("bindings", {})
        else:
            repair_path = local_review_repair_db_path(snapshot.repository)
            if not repair_path.is_file():
                continue
            repairs = repairs or LocalReviewRepairStore(repair_path)
            repair = repairs.get(request, generation.bundle_reference)
            if repair is None or repair.result_sha != head_sha:
                continue
            bindings = {}
        for item in generation.settlements:
            if item.settlement is not BlockerSettlement.CORRECTED:
                verified.pop(item.blocker_id, None)
                continue
            binding = bindings.get(item.blocker_id)
            verified[item.blocker_id] = ScopedFeedbackBinding(binding["base_sha"], binding["adoption"], binding["discussion"], tuple(tuple(scope) for scope in binding["canonical_scope"])) if binding else None
    return verified


def _target_identity(repository: str, pr_number: int, target: ClaimedReviewThread) -> str:
    from .pr_processor import _review_feedback_identity
    from .util.gh_cache import ReviewThread, ReviewThreadComment

    return _review_feedback_identity(f"{repository}#{pr_number}:local:", ReviewThread(id=target.thread_id, comments=[ReviewThreadComment(database_id=target.root_comment_database_id)]), 0)


def run_pending_local_repair_verification(
    repository: str,
    pr_number: int,
    head_sha: str,
    *,
    base_sha: str = "",
    bind_targets: Callable[[Sequence[ClaimedReviewThread]], dict[str, ScopedFeedbackBinding]] | None = None,
    select_threads: Callable[[], Sequence[ClaimedReviewThread]],
    linked_issue_contract: Callable[[], str],
    worktree: Callable[[], object],
    publish: Callable[[AdversarialValidationResult, bool, Callable[[], None]], bool],
    head_is_current: Optional[Callable[[], bool]] = None,
    ledger: Optional[RepairAllowanceLedger] = None,
    repair_store: Optional[LocalReviewRepairStore] = None,
    verification_store: Optional[LocalRepairVerificationStore] = None,
    backend_manager: Optional[BackendManager] = None,
    retry_failed: bool = False,
    github_client: Optional[GitHubClient] = None,
    external_source: Optional[Callable[[], Path]] = None,
) -> AdversarialValidationResult:
    """Check unsettled roots once unless an operator explicitly retries failure."""
    from contextlib import AbstractContextManager, nullcontext

    ledger = ledger or RepairAllowanceLedger()
    snapshot = ledger.get_snapshot("https://api.github.com", repository, pr_number)
    generation = snapshot.get_outstanding_generation()
    if generation is None or generation.owning_identity != "local-review-repair" or generation.lifecycle_state != GenerationLifecycleState.PENDING_REVALIDATION:
        raise RuntimeError("no completed local repair generation awaits verification")
    settled = {item.blocker_id for item in generation.settlements}
    pending = tuple(identity for identity in generation.covered_blocker_ids if identity not in settled)
    repair_store = repair_store or LocalReviewRepairStore(local_review_repair_db_path(repository))
    verification_store = verification_store or LocalRepairVerificationStore(local_review_repair_db_path(repository).with_name("local_review_verifications.sqlite3"))
    request = LocalReviewRepairRequest(repository, pr_number, repository, "", head_sha, (), "")
    record = repair_store.get(request, generation.bundle_reference)
    result = AdversarialValidationResult(result="INCONCLUSIVE", local_repair_generation_id=generation.generation_id, summary="Independent verification of pending local corrections only.")
    checkpoint = verification_store.get(generation.generation_id, head_sha)
    external = None
    source = None
    result_sha = record.result_sha if record else ""
    if record and not result_sha:
        receipt = repair_store.external_evidence(request, record, generation.generation_id)
        if receipt:
            from .external_correction import ExternalCorrection, bind_external

            if github_client is None or head_is_current is None or external_source is None:
                raise RuntimeError("External verification requires live authority")
            source = external_source()
            spec = ExternalCorrection(**receipt["request"])
            status, external = bind_external(github_client, spec, source=source)
            if status != "already-bound" or receipt != asdict(external):
                raise RuntimeError("External correction binding changed")
            result_sha = head_sha
            result.external_correction_request_id = external.request.request_id
            result.external_correction_source_job = external.verification_source_job
            if checkpoint.phase == "completed" and checkpoint.published:
                if missing_result_report(checkpoint.response, pending[0]):
                    retry_failed = True

    def require_current_binding() -> None:
        if external is not None:
            assert github_client is not None and source is not None
            status, current = bind_external(github_client, external.request, source=source)
            if status != "already-bound" or current != external:
                raise RuntimeError("External correction binding changed")

    def checked_targets() -> Sequence[ClaimedReviewThread]:
        selected = select_threads()
        if external and (len(selected) != 1 or selected[0].thread_id != external.thread or _target_identity(repository, pr_number, selected[0]) != pending[0] or hashlib.sha256(selected[0].original_finding.encode()).hexdigest() != external.body_digest):
            raise RuntimeError("External verification target changed")
        return selected

    retry_claimed = False
    if retry_failed and verification_store.retry_failed(generation.generation_id, head_sha, checkpoint):
        retry_claimed = True
        reserved = verification_store.get(generation.generation_id, head_sha)
        checkpoint = VerificationCheckpoint(attempt=reserved.attempt)
    if checkpoint.phase == "completed":
        saved = json.loads(checkpoint.response)
        # This exact failure occurs before worktree/backend entry. A newly
        # acquired root can safely resume it; uncertain or completed model
        # invocations retain the original once-per-generation/head checkpoint.
        missing_roots = saved.get("unverified", [])
        if not saved.get("dispositions") and missing_roots and all(item.get("reason") == "pending correction roots could not be acquired" and not item.get("thread_id") for item in missing_roots):
            if select_threads():
                retry_claimed = verification_store.reclaim_missing_roots(generation.generation_id, head_sha, checkpoint)
                checkpoint = VerificationCheckpoint() if retry_claimed else verification_store.get(generation.generation_id, head_sha)
    bindings: dict[str, ScopedFeedbackBinding] = {}
    if checkpoint.phase == "completed":
        payload = json.loads(checkpoint.response)
        base_sha = payload.get("base_sha", "")
        result.summary = payload["summary"]
        result.thread_dispositions = _extract_thread_dispositions(payload["dispositions"])
        result.unverified_local_repairs = [UnverifiedLocalRepair(**item) for item in payload["unverified"]]
    elif checkpoint.phase or (not retry_claimed and not verification_store.claim(generation.generation_id, head_sha)):
        result.local_repair_verification_pending = True
        result.unverified_local_repairs = [UnverifiedLocalRepair(identity, reason="Prior verification invocation is still executing or indeterminate; it will not be repeated at the same commit.") for identity in pending]
        if not checkpoint.diagnostic_published:
            require_current_binding()
            may_send = verification_store.reserve_publication(generation.generation_id, head_sha, "", diagnostic=True)
            if not publish(result, may_send, require_current_binding):
                raise RuntimeError("pending verification diagnostic publication is unconfirmed")
            verification_store.mark_published(generation.generation_id, head_sha, "", diagnostic=True)
        return result
    else:
        targets: Sequence[ClaimedReviewThread] = ()
        try:
            if record is None or not result_sha:
                raise RuntimeError(MISSING_RESULT)
            if result_sha == record.head_sha and head_sha == record.head_sha:
                raise RuntimeError("local correction produced no new commit; repeating verification of the unchanged implementation is suppressed")
            targets = checked_targets()
            if not targets:
                raise RuntimeError("pending correction roots could not be acquired")
            if bind_targets is not None and external is None:
                bindings = bind_targets(targets)
            if backend_manager is None:
                from .cli_helpers import resolve_adversarial_validation_availability

                backend_manager = resolve_adversarial_validation_availability(validation_kind="pr").backend_manager
            if backend_manager is None:
                raise RuntimeError("no read-only verification backend is available")
            prompt = render_prompt(
                "pr.local_repair_verification",
                repo_name=repository,
                pr_number=pr_number,
                head_sha=head_sha,
                generation_id=generation.generation_id,
                baseline_sha=record.head_sha,
                pending_threads=render_claimed_review_threads_section(targets, pending_local_correction=True),
                linked_issue_contract=linked_issue_contract(),
            )
            context = nullcontext(source) if source is not None else worktree()
            if not isinstance(context, AbstractContextManager):
                raise RuntimeError("exact-head verification worktree is unavailable")
            with context as directory:
                ancestry = CommandExecutor.run_command(["git", "merge-base", "--is-ancestor", result_sha, head_sha], cwd=str(directory))
                if not ancestry.success:
                    raise RuntimeError("current head does not contain the completed local correction")
                for boundary in ("before", "after"):
                    observed = CommandExecutor.run_command(["git", "rev-parse", "HEAD"], cwd=str(directory))
                    if not observed.success or observed.stdout.strip() != head_sha:
                        raise RuntimeError(f"verification worktree head mismatch {boundary} reviewer invocation")
                    if boundary == "before":
                        if external and head_is_current and not head_is_current():
                            raise RuntimeError("External correction head changed before verification")
                        token = bind_command_execution_cwd(str(directory))
                        try:
                            response = run_llm_prompt(prompt, backend_manager=backend_manager, is_noedit=True)
                        finally:
                            reset_command_execution_cwd(token)
                payload = json.loads(response)
                if not isinstance(payload, dict) or set(payload) != {"thread_dispositions"}:
                    raise RuntimeError("verification response must contain only requested thread dispositions")
                dispositions = _extract_thread_dispositions(payload["thread_dispositions"])
                allowed = {thread.thread_id for thread in targets}
                if any(item.thread_id not in allowed for item in dispositions):
                    raise RuntimeError("verification response included unrelated threads")
                result.thread_dispositions = dispositions
        except Exception as exc:
            reason = redact_string(str(exc))[:2000]
            known_threads = {_target_identity(repository, pr_number, target): target.thread_id for target in targets}
            result.unverified_local_repairs = [UnverifiedLocalRepair(identity, known_threads.get(identity, ""), reason) for identity in pending]
        if not result.unverified_local_repairs:
            disposition_by_thread = {item.thread_id: item for item in result.thread_dispositions}
            target_by_identity = {_target_identity(repository, pr_number, target): target for target in targets}
            for identity in pending:
                target = target_by_identity.get(identity)
                if target is None:
                    result.unverified_local_repairs.append(UnverifiedLocalRepair(identity, reason="Original correction root is missing, truncated, or unauthenticated; it was not verified."))
                    continue
                disposition = disposition_by_thread.get(target.thread_id)
                if disposition is None or disposition.status == "INCONCLUSIVE":
                    reason = f"{disposition.rationale}; {disposition.evidence}" if disposition else "Reviewer omitted the required disposition; this target was not verified."
                    result.unverified_local_repairs.append(UnverifiedLocalRepair(identity, target.thread_id, reason))
        if bindings and bind_targets is not None:
            try:
                current = bind_targets(checked_targets())
            except Exception:
                current = {}
            addressed = {item.thread_id: item for item in result.thread_dispositions if item.status == "ADDRESSED"}
            stable = {}
            for target in targets:
                identity = _target_identity(repository, pr_number, target)
                binding = bindings.get(identity)
                disposition = addressed.get(target.thread_id)
                if binding is None or current.get(identity) != binding or disposition is None:
                    continue
                stable[identity] = binding
            bindings = stable
        result.summary = f"Verification limited to {len(pending)} pending local correction target(s): {len(result.thread_dispositions)} disposition(s) returned, {len(result.unverified_local_repairs)} target(s) NOT verified. No full PR validation was performed."
        if external:
            result.summary += f" External correction evidence request {external.request.request_id}, workflow run {external.request.run_id}."
        if checkpoint.attempt:
            result.summary += f" Explicit verification retry: {checkpoint.attempt}. Earlier failed reports are retained."
        verification_store.complete(generation.generation_id, head_sha, result, base_sha=base_sha, bindings=bindings)
    if not checkpoint.published:
        expected_response = checkpoint.response or _verification_response(result, base_sha, bindings)
        require_current_binding()
        may_send = verification_store.reserve_publication(generation.generation_id, head_sha, expected_response)
        if not publish(result, may_send, require_current_binding):
            raise RuntimeError("pending local verification report publication is unconfirmed; no new reviewer invocation will be started")
        if not verification_store.mark_published(generation.generation_id, head_sha, expected_response):
            raise RuntimeError("verification report changed before publication confirmation")
    if head_is_current is not None and not head_is_current():
        raise RuntimeError("PR head changed before verification settlement; the pinned report is retained without settling pending corrections")
    target_label = f"{head_sha} against {base_sha}" if base_sha else head_sha
    observations = []
    # Recover identities from the same authoritative roots, preserving covered scope.
    if result.thread_dispositions:
        for target in checked_targets():
            identity = _target_identity(repository, pr_number, target)
            disposition = next((item for item in result.thread_dispositions if item.thread_id == target.thread_id), None)
            if disposition and disposition.status in {"ADDRESSED", "STILL_VALID"}:
                observations.append(ValidationObservation(identity, disposition.status == "STILL_VALID", validation_seq=time.time_ns(), evidence=f"scoped independent verification at {target_label}: {disposition.evidence}"))
    require_current_binding()
    settle_local_review_repair_validation(repository, pr_number, head_sha, tuple(observations), ledger=ledger, store=repair_store, expected_generation_id=generation.generation_id, external_request_id=result.external_correction_request_id, external_source=source)
    return result
