"""Same-thread corrections for verified ordinary synchronous publications."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from contextvars import ContextVar
from dataclasses import astuple, dataclass

from .codex_exec_cloud_progress import CloudInvocationIdentity, CloudProgressStore, thread_uuid
from .codex_exec_cloud_push import CloudDelivery, staging_ref
from .local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobRecord, LocalJobState, LocalJobStore, RetainedPRRepairClaim, default_local_job_db_path
from .muse_background_observation import MuseJobObservationContext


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
        raise ValueError("Cloud invocation start is missing or ambiguous")
    execution, thread = rows[0][:2]
    if not thread_uuid(thread) or (requested and thread != requested) or source.cloud_edit_transport != "push" or not source.invocation_input or hashlib.sha256(source.invocation_input.encode()).hexdigest() != source.input_identity:
        raise ValueError("Original Cloud invocation is unavailable")
    return execution, thread


@dataclass(frozen=True)
class PendingCorrection:
    job_id: str
    execution: str
    origin: str
    thread: str
    prior: str
    digest: str
    native_turn: str | None = None


class UnconfirmedCorrection(ValueError):
    def __init__(self, intent: PendingCorrection):
        super().__init__("Unconfirmed or conflicting Cloud correction. Reconcile without resending")
        self.intent = intent


# Only publication revalidation for this exact send may inspect its prefix.
# Admission and claim_correction always require the entire confirmed chain.
_revalidating: ContextVar[PendingCorrection | None] = ContextVar("cloud_correction_revalidation", default=None)


def _chain(db: sqlite3.Connection, source: LocalJobRecord, old: LocalJobRecord | None, pending: PendingCorrection | None = None) -> _ThreadHistory:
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
        found = False
        for job, run, origin, prior, turn, digest_sent in db.execute("SELECT job_id,execution_id,origin,prior_turns,native_turn,request_sha256 FROM cloud_pr_sends WHERE thread_id=? ORDER BY rowid", (thread,)):
            intent = PendingCorrection(job, run, origin, thread, prior, digest_sent, turn)
            current = pending == intent
            if found or origin != source.job_id or not db.execute("SELECT 1 FROM codex_cloud_starts WHERE job_id=? AND execution_id=? AND requested_thread=? AND thread_id=? AND status='observed'", (job, run, thread, thread)).fetchone():
                raise ValueError("Unconfirmed or conflicting Cloud correction. Reconcile without resending")
            previous = json.loads(prior)
            if not turns and len(previous) == 1:
                turns = previous
            if turns != previous or turn in turns:
                raise ValueError("Cloud correction history changed")
            if turn is None and pending is None:
                raise UnconfirmedCorrection(intent)
            if current:
                found = True
            elif turn:
                turns.insert(0, turn)
            else:
                raise ValueError("Missing native correction identity")
            starts += 1
        if pending and not found:
            raise ValueError("Cloud correction intent changed")
    count = db.execute("SELECT COUNT(*) FROM codex_cloud_starts WHERE thread_id=? OR requested_thread=?", (thread, thread)).fetchone()[0]
    if count != starts:
        raise ValueError("Cloud implementation thread has conflicting work")
    return _ThreadHistory(thread, execution, original_ref, tuple(turns), continuation, digest)


def publication_origin(store: LocalJobStore, source: LocalJobRecord) -> str:
    old = _predecessor(store, source)
    with store._operation_connection() as db:
        db.execute("BEGIN")
        thread = _chain(db, source, old, _revalidating.get()).thread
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


def follows_pr_head(job: LocalJobRecord) -> bool:
    """Only a recorded implementation-thread CI instruction can follow the branch."""
    return job.kind is LocalJobKind.PR_CI_FAILURE and bool(correction_origin(job))


def ci_followup_attempt(job_id: str) -> str:
    return hashlib.sha256(f"cloud-pr-ci-followup:{job_id}".encode()).hexdigest()


def ci_followup_input(job: LocalJobRecord) -> tuple[str, str] | None:
    if not follows_pr_head(job):
        return None
    captured = json.loads(json.loads(job.invocation_input)["invocation_input"])
    if "ci_followup_job" not in captured:
        return None
    predecessor, instruction = captured["ci_followup_job"], captured.get("ci_followup_instruction")
    if (
        not isinstance(predecessor, str)
        or not re.fullmatch("[0-9a-f]{64}", predecessor)
        or not isinstance(instruction, str)
        or not instruction.strip()
        or "\0" in instruction
        or job.upstream_attempt != ci_followup_attempt(predecessor)
        or hashlib.sha256(job.invocation_input.encode()).hexdigest() != job.input_identity
    ):
        raise ValueError("Cloud PR CI follow-up input changed")
    return predecessor, instruction


def stopped_ci_repair(store: LocalJobStore, repository: str, number: int, job_id: str) -> tuple[LocalJobRecord, RetainedPRRepairClaim]:
    job = store.get(job_id)
    if not job or (job.repository, job.target_number, job.kind) != (repository, number, LocalJobKind.PR_CI_FAILURE):
        raise ValueError("Stopped job does not identify this PR's CI repair")
    if job.state is not LocalJobState.SETTLED or not job.provider_entered or job.invocation_outcome not in (InvocationOutcome.FAILED, InvocationOutcome.CANNOT_FIX):
        raise ValueError("PR CI repair has no settled refusal")
    claim = store.get_pr_repair_claim(job_id)
    if (
        not follows_pr_head(job)
        or job.cloud_edit_transport != "push"
        or not claim
        or (claim.repository, claim.pr_number, claim.head_repository, claim.base_repository) != (repository, number, repository, repository)
        or job.source_commit != claim.head_sha
        or job.source_ref != claim.workspace_source_ref
    ):
        raise ValueError("Stopped Cloud PR CI repair lacks exact admitted source authority")
    artifact = store.get_execution_result_artifact(job_id, job.execution_incarnation)
    if not artifact or artifact.artifact_id != job.result_reference or artifact.outcome is not job.invocation_outcome:
        raise ValueError("Stopped Cloud PR CI repair lacks its execution result")
    manifest = json.loads(artifact.output)
    expected = {
        "schema_version": 1,
        "job_id": job_id,
        "execution_incarnation": job.execution_incarnation,
        "outcome": artifact.outcome.value,
        "repository": repository,
        "pr_number": number,
        "kind": job.kind.value,
        "head_repository": claim.head_repository,
        "head_ref": claim.head_ref,
        "head_sha": claim.head_sha,
        "actual_head": claim.head_sha,
        "base_repository": claim.base_repository,
        "base_ref": claim.base_ref,
        "base_sha": claim.base_identity,
        "changed_files": [],
    }
    seal = hashlib.sha256(json.dumps([job_id, job.execution_incarnation, artifact.outcome.value, artifact.output], separators=(",", ":")).encode()).hexdigest()
    if not isinstance(manifest, dict) or seal != artifact.artifact_id or any(manifest.get(k) != v for k, v in expected.items()):
        raise ValueError("Stopped Cloud PR CI repair lacks a verified no-edit result")
    return job, claim


def verify_ci_followup_turn(store: LocalJobStore, stopped: LocalJobRecord, origin: str, ids: tuple[str, ...]) -> None:
    from .cloud_followup_history import read_history

    _, thread, source_id = origin.split(":", 2)
    with store._operation_connection() as db:
        execution, _ = _start(db, stopped, thread)
        receipt = db.execute(
            "SELECT native_turn,request_sha256,prior_turns FROM cloud_pr_sends WHERE job_id=? AND execution_id=? AND origin=? AND thread_id=?",
            (stopped.job_id, execution, source_id, thread),
        ).fetchone()
    if not receipt or not receipt[0] or not ids or receipt[0] != ids[0] or json.loads(receipt[2]) != list(ids[1:]):
        raise ValueError("Stopped Cloud PR CI repair is not the latest confirmed correction")
    current, _, turn = read_history(thread, retained_turn=receipt[0])
    if current != ids or turn.refused or turn.answer != "CANNOT_FIX" or hashlib.sha256(turn.request.encode()).hexdigest() != receipt[1] or staging_ref(stopped, execution) not in turn.request:
        raise ValueError("Stopped Cloud PR CI repair lacks the matching native CANNOT_FIX turn")


def ci_evidence(repository: str, tested: str, failures: tuple[str, ...]) -> dict[str, object]:
    """Derive links only from the selected native failure identities."""
    if not re.fullmatch(r"[0-9a-f]{40}", tested) or not failures:
        raise ValueError("Missing CI revision or failure")
    urls = []
    for failure in failures:
        run = re.fullmatch(r"workflow:[0-9]+:run:([0-9]+):attempt:([0-9]+|None)", failure)
        check = re.fullmatch(r"check:[0-9]+:([0-9]+)", failure)
        if run:
            attempt = "" if run[2] == "None" else f"/attempts/{run[2]}"
            urls.append(f"https://github.com/{repository}/actions/runs/{run[1]}{attempt}")
        elif check:
            urls.append(f"https://github.com/{repository}/runs/{check[1]}")
        else:
            raise ValueError("Invalid native CI failure identity")
    return {"ci_tested_sha": tested, "failed_ci_urls": urls}


def _verify_ci_owner(store: LocalJobStore, job: LocalJobRecord, source: LocalJobRecord) -> None:
    """Check the admitted publication against controller state without reopening PR routing."""
    from .cloud_manager import CloudManager
    from .codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository
    from .implementation_slots import ImplementationOwner, ImplementationSlotRepository, ImplementationSlotSnapshot
    from .issue_dispatch import IssueAttemptIdentity
    from .issue_publication_recovery import validate_publication_receipts
    from .local_job_handoff import InvocationOutcome, LocalJobState
    from .managed_implementation_contract import ManagedImplementationContracts
    from .pr_automation_guard import PRGuardStore
    from .specification_repository import specification_pair_identity

    repo, number = job.repository, job.target_number
    contracts = ManagedImplementationContracts()
    role = contracts.product_role(repo, number, require_managed=True)
    claim = store.get_pr_repair_claim(job.job_id)
    if (
        not role
        or not claim
        or role.publication_attempt != source.job_id
        or role.members != (source.target_number,)
        or (role.head_repository, role.head_ref, role.target_branch) != (repo, source.work_branch, source.implementation_target_branch)
        or (claim.head_ref, claim.base_ref) != (role.head_ref, role.target_branch)
        or (source.kind, source.state, source.invocation_outcome) != (LocalJobKind.ISSUE_IMPLEMENTATION, LocalJobState.SETTLED, InvocationOutcome.COMPLETED)
        or not source.provider_entered
        or store.get(source.job_id) != source
        or store.get_effect_strict(source.job_id, source.execution_incarnation, "operator_recovery") is not None
    ):
        raise ValueError("Cloud CI publication identity changed")
    validate_publication_receipts(store, source, number)
    for name in ("commit", "push", "pr", "association", "pr_dispatch"):
        effect = store.get_effect_strict(source.job_id, source.execution_incarnation, name)
        if not effect or effect.state != "completed" or (name in ("pr", "association") and effect.evidence != str(number)):
            raise ValueError("Cloud CI publication receipt changed")
        if name == "pr_dispatch" and effect.evidence not in (f"accepted:{number}", f"reconciled:{number}", "publisher returned after create boundary"):
            raise ValueError("Cloud CI dispatch is not confirmed")
    owner = ImplementationOwner("issue", source.target_number)
    slots = ImplementationSlotRepository(repo, 1)
    snapshot = slots.snapshot()
    if not isinstance(snapshot, ImplementationSlotSnapshot) or slots.owner_incarnation(owner) != source.owner_incarnation or slots.implementation_generation(owner) != source.owner_generation or not any(item.owner == owner and number in item.implementation_prs for item in snapshot.owners):
        raise ValueError("Cloud CI implementation owner changed")
    state = contracts.work.work(repo, source.target_number)
    organization, project = repo.split("/")
    identity = IssueAttemptIdentity(organization, project, source.target_number, source.upstream_attempt)
    dispatch = contracts.dispatch_guard.inspect(identity, import_legacy=False)
    if (
        state.terminal
        or not state.adopted
        or state.adopted.adoption_id != job.adopted_specification_id
        or source.adopted_specification_id != job.adopted_specification_id
        or specification_pair_identity(state.adopted.pair) != source.specification_pair_identity
        or contracts.work.implementation_attempt_adoption(repo, source.target_number, source.upstream_attempt, source.upstream_incarnation) != job.adopted_specification_id
        or not dispatch
        or (dispatch.provider.casefold(), dispatch.backend_name, dispatch.claim_incarnation) != ("codex-exec-cloud", job.backend_name, source.upstream_incarnation)
        or dispatch.provider_reference not in ("", source.job_id)
        or not contracts.dispatch_guard.contract_admission(identity, source.upstream_incarnation)
        or CloudManager(repo).read_bindings_strict().get(str(number)) is not None
        or CodexPrAttributionRepository(repo).get(number).disposition is not AttributionDisposition.UNRESOLVED
        or not PRGuardStore().status(repo, number).allowed
    ):
        raise ValueError("Cloud CI implementation authority changed")


def verify_correction_history(jobs: LocalJobStore, source: LocalJobRecord, thread: str) -> tuple[_ThreadHistory, tuple[str, ...], LocalJobRecord | None]:
    """Read the native implementation and prior turns without reserving a send."""
    from .cloud_followup_history import read_history

    old = _predecessor(jobs, source)
    with jobs._operation_connection() as db:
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
    artifact = jobs.get_execution_result_artifact(source.job_id, source.execution_incarnation)
    if not artifact or artifact.artifact_id != source.result_reference or json.loads(artifact.output).get("output") != summary:
        raise ValueError("Original Cloud answer disagrees with the published implementation")
    return chain, ids, old


def claim_correction(delivery: CloudDelivery, identity: CloudInvocationIdentity, payload: str) -> tuple[str, ...]:
    managed = delivery.managed
    job = managed.job
    origin = correction_origin(job)
    _, thread, key = origin.split(":", 2)
    source = managed.store.get(key)
    if not source or source.repository != job.repository or source.diagnostic != f"pr:{job.target_number}" or source.backend_name != job.backend_name or identity.requested_thread != thread:
        raise ValueError("Cloud correction target changed")
    chain, ids, old = verify_correction_history(managed.store, source, thread)
    followup = ci_followup_input(job)
    if followup:
        stopped, prior = stopped_ci_repair(managed.store, job.repository, job.target_number, followup[0])
        current = managed.store.get_pr_repair_claim(job.job_id)
        if (
            correction_origin(stopped) != origin
            or stopped.backend_name != job.backend_name
            or stopped.adopted_specification_id != job.adopted_specification_id
            or job.source_commit != prior.head_sha
            or job.source_ref != prior.workspace_source_ref
            or not current
            or (current.repository, current.pr_number, current.head_repository, current.base_repository) != (prior.repository, prior.pr_number, prior.head_repository, prior.base_repository)
            or current.workspace_source_ref != prior.workspace_source_ref
        ):
            raise ValueError("Cloud PR CI follow-up source or authority changed")
        # Finish the remote history read before the final authority and ref checks.
        verify_ci_followup_turn(managed.store, stopped, origin, ids)
    store = CloudProgressStore.for_job_store(managed.store)
    if not managed.authorize_entry or not managed.authorize_entry(job):
        raise ValueError("Cloud PR correction authority changed")
    delivery.verify()
    if follows_pr_head(job):
        _verify_ci_owner(managed.store, job, source)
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


def confirm_correction(store: CloudProgressStore, identity: CloudInvocationIdentity, before: tuple[str, ...], payload: str, answer: str, *, ci: bool = False) -> None:
    from .cloud_followup_history import read_history

    ids, turn, result = read_history(identity.requested_thread, before=before, expected=payload)
    if ids != (turn, *before) or result.answer != answer or result.refused:
        raise ValueError("Uncertain Cloud PR correction. Do not resend")
    if answer != "CANNOT_FIX" and not (ci and answer == "NO_CHANGE"):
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


class ControllerHistoryBoundary(ValueError):
    """All receipts form one chain, but its tip is not the native PR head."""

    def __init__(self, source: LocalJobRecord, tip: str, head: str) -> None:
        super().__init__("Cloud PR head lacks exact controller publication history")
        self.source = source
        self.tip = tip
        self.head = head


def verify_repair_history(store: LocalJobStore, source: LocalJobRecord, number: int, published: str, head: str, *, github, ci: bool) -> None:
    """Connect publication to HEAD through the two controller publication journals."""
    from .durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger
    from .local_job_workspace_cleanup import authenticated_successful_disposition
    from .local_review_repair import LocalReviewRepairStore, local_review_repair_db_path
    from .pr_correction_job import PRCorrectionJobAdapter
    from .review_identity_recovery import is_unsent_identity_checkpoint, owns_identity_recovery_generation

    repository = source.repository
    source_head = published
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
        # A committed late receipt can precede workspace handoff or local
        # settlement, including the final allowance write after a refusal.
        retained = {}
        if not ci and db.execute("SELECT 1 FROM sqlite_master WHERE name='cloud_pr_recoveries'").fetchone():
            rows = db.execute("SELECT s.job_id,s.execution_id,s.origin,s.thread_id,s.prior_turns,s.request_sha256,s.native_turn " "FROM cloud_pr_sends s JOIN cloud_pr_recoveries r ON r.job_id=s.job_id " "WHERE s.origin=? AND s.native_turn IS NOT NULL LIMIT 5", (source.job_id,)).fetchall()
            if len(rows) > 4:
                raise ValueError("Excessive recovered Cloud turns")
            retained = {row[0]: PendingCorrection(*row) for row in rows}
    if len(reviews) > 250:
        raise ValueError("Excessive review correction history")
    unsent_checkpoint = False
    for (job_id,) in reviews:
        job = store.get(job_id)
        if not job:
            raise ValueError("Review correction disappeared")
        request = PRCorrectionJobAdapter._request(job)
        review = LocalReviewRepairStore(local_review_repair_db_path(repository)).get(request)
        if review and job_id in retained and _revalidating.get() != retained[job_id]:
            if review.phase == "indeterminate":
                raise UnconfirmedCorrection(retained[job_id])
            if review.terminal_refusal:
                generation = RepairAllowanceLedger().get_snapshot("https://api.github.com", repository, number).get_outstanding_generation()
                if generation and generation.lifecycle_state is GenerationLifecycleState.CONFIRMED_DELIVERED and generation.generation_id == job.owner_generation and generation.bundle_reference == request.attempt_id:
                    raise UnconfirmedCorrection(retained[job_id])
        if not review or not review.result_sha or review.result_sha == review.head_sha:
            continue
        if review.head_sha in advances or (review.local_job_id, request.repository, request.pr_number, review.head_ref, review.head_sha, request.adopted_specification_id) != (job_id, repository, number, source.work_branch, request.head_sha, source.adopted_specification_id):
            raise ValueError("Review publication is unresolved or contradictory")
        if review.phase != "awaiting_validation":
            if ci or unsent_checkpoint or review.head_sha != head or request.head_repository != repository or not correction_origin(job) or request.recovered_origin.rsplit(":", 1)[-1] != source.job_id or not is_unsent_identity_checkpoint(store, job, review):
                raise ValueError("Review publication is unresolved or contradictory")
            generation = RepairAllowanceLedger().get_snapshot("https://api.github.com", repository, number).get_outstanding_generation()
            if not owns_identity_recovery_generation(job, review, generation):
                raise ValueError("Unsent review checkpoint no longer owns its repair allowance")
            # This candidate is eligible for ordinary reconciliation at the
            # current tip. It supplies no evidence of a published advance.
            unsent_checkpoint = True
            continue
        advances[review.head_sha] = review.result_sha
    while published != head and published in advances:
        published = advances.pop(published)
    if unsent_checkpoint and (published != head or advances):
        raise ValueError("Unsent review checkpoint is outside the confirmed publication history")
    if published != head and (ci or head in advances.values()):
        # The PR may have advanced independently since CI ran. Native ancestry
        # from the initial publication was checked by the caller. Require any
        # subsequent controller publications to remain on this same history.
        for tip in (published, *advances.values()):
            if tip != head and tip != source_head:
                github.require_pr_publication_descendant_strict(repository, tip, head)
        for parent in advances:
            github.require_pr_publication_descendant_strict(repository, source_head, parent)
    elif advances:
        raise ValueError("Cloud PR head lacks exact controller publication history")
    elif published != head:
        raise ControllerHistoryBoundary(source, published, head)


def correction_authorized(managed: MuseJobObservationContext, pending: PendingCorrection) -> bool:
    """Recheck the original route without admitting any additional sends."""
    token = _revalidating.set(pending)
    try:
        return managed.authorize_entry is not None and managed.authorize_entry(managed.job)
    finally:
        _revalidating.reset(token)


def recover_correction(managed: MuseJobObservationContext, identity: CloudInvocationIdentity, pending: PendingCorrection, *, prepare: Callable[[str], None] | None = None) -> str:
    """Confirm one disconnected send, never a newest-turn guess or a new send."""
    from .cloud_followup_history import read_history

    job = managed.job
    store = managed.store
    source = store.get(pending.origin)
    if not source or source.repository != job.repository or source.backend_name != job.backend_name or source.diagnostic != f"pr:{job.target_number}" or correction_origin(job) != f"cloud-publication:{pending.thread}:{source.job_id}":
        raise ValueError("Cloud correction publication changed")
    old = _predecessor(store, source)

    def check(db: sqlite3.Connection) -> tuple[str, ...]:
        for record in (job, source, old):
            if record is None:
                continue
            row = db.execute("SELECT * FROM local_jobs WHERE job_id=?", (record.job_id,)).fetchone()
            if not row or store._record(row) != record:
                raise ValueError("Cloud correction owner changed")
        rows = db.execute("SELECT * FROM codex_cloud_starts WHERE job_id=?", (job.job_id,)).fetchall()
        if len(rows) != 1 or CloudInvocationIdentity(*rows[0][:9]) != identity or rows[0][9:] != (pending.thread, "observed"):
            raise ValueError("Cloud correction start changed")
        if (
            not all((identity.workspace, identity.invocation_id, pending.execution, job.runner_owner, job.execution_incarnation))
            or pending.job_id != job.job_id
            or (identity.job_id, identity.repository, identity.target_number, identity.execution_incarnation, identity.executor_token, identity.requested_thread, identity.execution_id)
            != (job.job_id, job.repository, job.target_number, job.execution_incarnation, job.runner_owner, pending.thread, pending.execution)
        ):
            raise ValueError("Cloud correction invocation changed")
        chain = _chain(db, source, old, pending)
        if not chain.turns or chain.thread != pending.thread or json.dumps(chain.turns) != pending.prior:
            raise ValueError("Cloud correction prefix changed")
        return chain.turns

    def seal(turn: str, answer: str) -> str:
        material = [astuple(identity), astuple(pending)[:-1], job.owner_incarnation, job.owner_generation, job.source_commit, job.result_reference, turn, answer]
        return hashlib.sha256(json.dumps(material, separators=(",", ":")).encode()).hexdigest()

    def retained_answer(db: sqlite3.Connection) -> str | None:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='cloud_pr_recoveries'").fetchone():
            if pending.native_turn is not None:
                raise ValueError("Missing Cloud recovery table")
            return None
        row = db.execute("SELECT execution_id,native_turn,answer FROM cloud_pr_recoveries WHERE job_id=?", (job.job_id,)).fetchone()
        if pending.native_turn is None and row is None:
            return None
        if not pending.native_turn or not row or row[:2] != (pending.execution, pending.native_turn):
            raise ValueError("Cloud recovery receipt disagrees with intent")
        binding = db.execute("SELECT digest FROM cloud_pr_review_receipts WHERE job_id=?", (job.job_id,)).fetchone()
        if not binding or binding[0] != seal(row[1], row[2]):
            raise ValueError("Cloud recovery binding changed")
        return str(row[2])

    with store._operation_connection() as db:
        db.execute("BEGIN")
        before = check(db)
        retained = retained_answer(db)
    if retained is None:
        _, turn, result = read_history(pending.thread, before=before, request_sha256=pending.digest)
        answer = result.answer
        if result.refused or staging_ref(job, pending.execution) not in result.request:
            raise ValueError("Cloud correction lacks matching staging authority")
    else:
        answer = retained
    if answer != "CANNOT_FIX" and not (job.kind == LocalJobKind.PR_CI_FAILURE and answer == "NO_CHANGE"):
        CloudDelivery.parse_receipt(answer)
    if prepare:
        if store.get(job.job_id) != job:
            raise ValueError("Cloud correction owner changed")
        prepare(answer)
    if not correction_authorized(managed, pending):
        raise ValueError("Cloud correction authority changed")
    if follows_pr_head(job):
        _verify_ci_owner(store, job, source)
    with store._operation_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        check(db)
        if retained_answer(db) != retained:
            raise ValueError("Cloud recovery changed while verifying delivery")
        if retained is not None:
            return retained
        if db.execute("UPDATE cloud_pr_sends SET native_turn=? WHERE job_id=? AND execution_id=? AND native_turn IS NULL", (turn, job.job_id, pending.execution)).rowcount != 1:
            raise ValueError("Cloud correction was already recovered")
        db.execute("""CREATE TABLE IF NOT EXISTS cloud_pr_recoveries(
            job_id TEXT PRIMARY KEY, execution_id TEXT UNIQUE NOT NULL, native_turn TEXT NOT NULL, answer TEXT NOT NULL)""")
        db.execute("INSERT INTO cloud_pr_recoveries VALUES (?,?,?,?)", (job.job_id, pending.execution, turn, answer))
        if prepare is not None:
            db.execute("CREATE TABLE IF NOT EXISTS cloud_pr_review_receipts(job_id TEXT PRIMARY KEY, digest TEXT NOT NULL)")
            db.execute("INSERT INTO cloud_pr_review_receipts VALUES (?,?)", (job.job_id, seal(turn, answer)))
    return answer
