"""Same-thread corrections for verified ordinary synchronous publications."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass

from .codex_exec_cloud_progress import CloudInvocationIdentity, CloudProgressStore, thread_uuid
from .codex_exec_cloud_push import CloudDelivery, staging_ref
from .local_job_handoff import LocalJobKind, LocalJobRecord, LocalJobStore, default_local_job_db_path


def has_unbound_publication(repository: str, number: int) -> bool:
    """A missing role cannot turn a known controller publication into a local hint."""
    uri = default_local_job_db_path().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return db.execute("SELECT 1 FROM local_jobs WHERE repository=? AND kind=? AND diagnostic=? LIMIT 1", (repository, LocalJobKind.ISSUE_IMPLEMENTATION.value, f"pr:{number}")).fetchone() is not None


@dataclass(frozen=True)
class _ThreadHistory:
    thread: str
    execution: str
    original_ref: str
    turns: tuple[str, ...]
    continuation: str = ""
    request_digest: str = ""


def _predecessor(store: LocalJobStore, source: LocalJobRecord) -> LocalJobRecord | None:
    if not source.cloud_predecessor:
        return None
    from .cloud_issue_followup import stopped_job

    old = stopped_job(store, source.repository, source.target_number, source.cloud_predecessor, source)
    if old.owner_incarnation != source.owner_incarnation or old.result_reference != hashlib.sha256(json.dumps([old.job_id, old.execution_incarnation, old.invocation_outcome, "CANNOT_FIX"], separators=(",", ":")).encode()).hexdigest():
        raise ValueError("Stopped Cloud implementation owner or result changed")
    return old


def _start(db: sqlite3.Connection, source: LocalJobRecord, requested: str = "") -> tuple[str, str]:
    rows = db.execute("SELECT execution_id, thread_id, invocation_id, workspace, repository, target_number, execution_incarnation, executor_token, requested_thread, status FROM codex_cloud_starts WHERE job_id=?", (source.job_id,)).fetchall()
    if len(rows) != 1 or not all(rows[0][:8]) or tuple(rows[0][4:]) != (source.repository, source.target_number, source.execution_incarnation, source.runner_owner, requested, "observed"):
        raise ValueError("Original Cloud implementation start is missing or ambiguous")
    execution, thread = rows[0][:2]
    if not thread_uuid(thread) or (requested and thread != requested) or source.cloud_edit_transport != "push" or not source.invocation_input or hashlib.sha256(source.invocation_input.encode()).hexdigest() != source.input_identity:
        raise ValueError("Original Cloud invocation is unavailable")
    return execution, thread


def _chain(db: sqlite3.Connection, source: LocalJobRecord, old: LocalJobRecord | None) -> _ThreadHistory:
    original = old or source
    execution, thread = _start(db, original)
    original_ref = staging_ref(original, execution)
    turns: list[str] = []
    continuation = digest = ""
    if old:
        execution, _ = _start(db, source, thread)
        receipt = db.execute(
            "SELECT prior_turns,native_turn,request_sha256 FROM cloud_issue_sends " "WHERE job_id=? AND execution_id=? AND thread_id=? AND staging_ref=? AND readback_commit IS NULL",
            (source.job_id, execution, thread, staging_ref(source, execution)),
        ).fetchone()
        if not receipt or not receipt[1] or not receipt[2]:
            raise ValueError("Missing confirmed Cloud Issue continuation")
        prior, continuation, digest = receipt
        turns = json.loads(prior)
        # Prior UI items are pinned by the controller before the Issue send.
        # They are never authority and cannot be added after the fact.
        if not isinstance(turns, list) or not turns or continuation in turns or len(set(turns)) != len(turns):
            raise ValueError("Ambiguous Cloud Issue history")
        turns.insert(0, continuation)
    starts = 2 if old else 1
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_pr_sends'").fetchone():
        for job, run, origin, prior, turn in db.execute("SELECT job_id,execution_id,origin,prior_turns,native_turn FROM cloud_pr_sends WHERE thread_id=? ORDER BY rowid", (thread,)):
            if origin != source.job_id or not turn or not db.execute("SELECT 1 FROM codex_cloud_starts WHERE job_id=? AND execution_id=? AND requested_thread=? AND thread_id=? AND status='observed'", (job, run, thread, thread)).fetchone():
                raise ValueError("Unconfirmed or conflicting Cloud correction. Reconcile without resending")
            previous = json.loads(prior)
            if not turns and len(previous) == 1:
                turns = previous
            if turns != previous or turn in turns:
                raise ValueError("Cloud correction history changed")
            turns.insert(0, turn)
            starts += 1
    count = db.execute("SELECT COUNT(*) FROM codex_cloud_starts WHERE thread_id=? OR requested_thread=?", (thread, thread)).fetchone()[0]
    if count != starts:
        raise ValueError("Cloud implementation thread has conflicting work")
    return _ThreadHistory(thread, execution, original_ref, tuple(turns), continuation, digest)


def publication_origin(store: LocalJobStore, source: LocalJobRecord) -> str:
    old = _predecessor(store, source)
    with store._operation_connection() as db:
        db.execute("BEGIN")
        thread = _chain(db, source, old).thread
    return f"cloud-publication:{thread}:{source.job_id}"


def correction_origin(job: LocalJobRecord) -> str:
    if job.kind not in (LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_REVIEW_CORRECTION):
        return ""
    # Local repair jobs can carry a plain prompt instead of a captured PR offer.
    if not job.invocation_input.lstrip().startswith("{"):
        return ""
    raw = json.loads(job.invocation_input)
    origin = raw.get("recovered_origin", "")
    return origin if origin.startswith("cloud-publication:") else ""


def claim_correction(delivery: CloudDelivery, identity: CloudInvocationIdentity, payload: str) -> tuple[str, ...]:
    from .cloud_followup_history import read_history

    managed = delivery.managed
    job = managed.job
    origin = correction_origin(job)
    _, thread, key = origin.split(":", 2)
    source = managed.store.get(key)
    if not source or source.repository != job.repository or source.diagnostic != f"pr:{job.target_number}" or source.backend_name != job.backend_name or identity.requested_thread != thread:
        raise ValueError("Cloud correction target changed")
    old = _predecessor(managed.store, source)
    store = CloudProgressStore.for_job_store(managed.store)
    with store._connect() as db:
        db.execute("BEGIN")
        chain = _chain(db, source, old)
    if chain.thread != thread:
        raise ValueError("Original Cloud thread changed")
    ids, first, original = read_history(thread)
    if ids != (chain.turns or (first,)) or not all(value in original.request for value in (chain.original_ref, source.repository, source.source_commit, (old or source).invocation_input)):
        raise ValueError("Cloud implementation request or current work disagrees with publication")
    implementation = original
    if old:
        from .cloud_issue_followup import check_delivery

        if original.answer != "CANNOT_FIX":
            raise ValueError("Cloud predecessor was not refused")
        current, _, implementation = read_history(thread, retained_turn=chain.continuation)
        passed, suffix = check_delivery(implementation, chain.execution, source.cloud_hosted_check or "none")
        if (
            current != ids
            or hashlib.sha256(implementation.request.encode()).hexdigest() != chain.request_digest
            or not all(value in implementation.request for value in (staging_ref(source, chain.execution), source.repository, source.source_commit, source.invocation_input))
            or not passed
            or not implementation.answer.endswith(suffix)
        ):
            raise ValueError("Cloud Issue continuation lacks matching native delivery evidence")
    _, summary = CloudDelivery.parse_receipt(implementation.answer)
    artifact = managed.store.get_execution_result_artifact(key, source.execution_incarnation)
    if not artifact or artifact.artifact_id != source.result_reference or json.loads(artifact.output).get("output") != summary:
        raise ValueError("Original Cloud answer disagrees with the published implementation")
    if not managed.authorize_entry or not managed.authorize_entry(job):
        raise ValueError("Cloud PR correction authority changed")
    delivery.verify()
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store._fence(db, identity)
        if _chain(db, source, old) != chain or db.execute("SELECT 1 FROM codex_cloud_starts WHERE job_id=?", (job.job_id,)).fetchone():
            raise ValueError("Cloud correction changed or already started")
        db.execute("""CREATE TABLE IF NOT EXISTS cloud_pr_sends(
            job_id TEXT PRIMARY KEY, execution_id TEXT UNIQUE NOT NULL, origin TEXT NOT NULL,
            thread_id TEXT NOT NULL, prior_turns TEXT NOT NULL, request_sha256 TEXT NOT NULL,
            native_turn TEXT, UNIQUE(thread_id, prior_turns))""")
        db.execute("INSERT INTO cloud_pr_sends VALUES (?,?,?,?,?,?,NULL)", (job.job_id, identity.execution_id, key, thread, json.dumps(ids), hashlib.sha256(payload.encode()).hexdigest()))
    return ids


def confirm_correction(store: CloudProgressStore, identity: CloudInvocationIdentity, before: tuple[str, ...], payload: str, answer: str) -> None:
    from .cloud_followup_history import read_history

    ids, turn, result = read_history(identity.requested_thread, before=before, expected=payload)
    if ids != (turn, *before) or result.answer != answer or result.refused:
        raise ValueError("Uncertain Cloud PR correction. Do not resend")
    if answer != "CANNOT_FIX":
        CloudDelivery.parse_receipt(answer)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store._fence(db, identity)
        if (
            db.execute(
                "UPDATE cloud_pr_sends SET native_turn=? WHERE job_id=? AND execution_id=? AND thread_id=? AND prior_turns=? AND request_sha256=? AND native_turn IS NULL",
                (turn, identity.job_id, identity.execution_id, identity.requested_thread, json.dumps(before), hashlib.sha256(payload.encode()).hexdigest()),
            ).rowcount
            != 1
        ):
            raise ValueError("Cloud correction intent changed")


def verify_repair_history(store: LocalJobStore, source: LocalJobRecord, number: int, published: str, head: str) -> None:
    """Connect publication to HEAD through the two controller publication journals."""
    from .local_job_workspace_cleanup import authenticated_successful_disposition
    from .local_review_repair import LocalReviewRepairStore, local_review_repair_db_path
    from .pr_correction_job import PRCorrectionJobAdapter

    repository = source.repository
    advances: dict[str, str] = {}
    for parent, repair in store.repair_push_attempts(repository, number, 250).items():
        claim = store.get_pr_repair_claim(repair.job_id)
        receipt = authenticated_successful_disposition(store, repair)
        if (
            not claim
            or not receipt
            or repair.adopted_specification_id != source.adopted_specification_id
            or (claim.head_repository, claim.head_ref, claim.base_repository, claim.base_ref, repair.source_commit) != (repository, source.work_branch, repository, source.implementation_target_branch, parent)
        ):
            raise ValueError("PR repair publication is unresolved or contradictory")
        advances[parent] = receipt[1].removeprefix("published:")
    with store._operation_connection() as db:
        reviews = db.execute("SELECT job_id FROM local_jobs WHERE repository=? AND target_number=? AND kind=? AND provider_entered=1 LIMIT 251", (repository, number, LocalJobKind.PR_REVIEW_CORRECTION.value)).fetchall()
    if len(reviews) > 250:
        raise ValueError("Excessive review correction history")
    for (job_id,) in reviews:
        job = store.get(job_id)
        if not job:
            raise ValueError("Review correction disappeared")
        request = PRCorrectionJobAdapter._request(job)
        review = LocalReviewRepairStore(local_review_repair_db_path(repository)).get(request)
        if not review or not review.result_sha or review.result_sha == review.head_sha:
            continue
        if (
            review.phase != "awaiting_validation"
            or review.head_sha in advances
            or (review.local_job_id, request.repository, request.pr_number, review.head_ref, review.head_sha, request.adopted_specification_id) != (job_id, repository, number, source.work_branch, request.head_sha, source.adopted_specification_id)
        ):
            raise ValueError("Review publication is unresolved or contradictory")
        advances[review.head_sha] = review.result_sha
    while published != head and published in advances:
        published = advances.pop(published)
    if advances or published != head:
        raise ValueError("Cloud PR head lacks exact controller publication history")
