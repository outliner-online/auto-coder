"""Durable producer for selected local PR CI and conflict repairs.

This boundary admits work only.  It deliberately does not invoke a model,
prepare a checkout, publish a result, or imply that CI/review/merge succeeded.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any, Callable

from .ci_repair_authority import CIRepairAuthority, evaluate_ci_repair_snapshot
from .local_job_handoff import LocalJobKind, LocalJobOffer, LocalJobRecord, LocalJobStore, LocalPRRepairEvidenceConsumed, PRRepairAdmission
from .local_review_repair import LocalReviewRepairStore
from .logger_config import get_logger
from .managed_implementation_contract import ManagedImplementationContracts
from .pr_repair_dispatch import RepairKind

logger = get_logger(__name__)


@dataclass
class LocalPRRepairAdmissionDiagnostic:
    reason: str = ""


@dataclass(frozen=True)
class LocalPRRepairOffer:
    repository: str
    pr_number: int
    head_repository: str
    head_ref: str
    head_sha: str
    base_repository: str
    base_ref: str
    base_identity: str
    kind: RepairKind
    backend_name: str
    upstream_attempt: str
    upstream_incarnation: str
    source_evidence_identity: str
    invocation_input: str
    implementation_execution_id: str = ""
    explicit_local_checkout: bool = False
    adopted_specification_id: str = ""
    recovered_origin: str = ""


OwnerAdmission = Callable[[LocalPRRepairOffer, dict[str, Any]], bool]


def _evidence_identity(values: tuple[str, ...]) -> str:
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def offer_local_pr_repair_job(
    request: LocalPRRepairOffer,
    github_client: Any,
    *,
    owner_admission: OwnerAdmission,
    ci_authority: CIRepairAuthority | None = None,
    conflict_eligible: bool = False,
    store: LocalJobStore | None = None,
    repair_store: LocalReviewRepairStore | None = None,
    diagnostic: LocalPRRepairAdmissionDiagnostic | None = None,
    opensandbox_route: str = "",
) -> LocalJobRecord | None:
    """Reconfirm routing/target facts and atomically offer an exact operation."""

    def refuse(reason: str) -> LocalJobRecord | None:
        if diagnostic is not None:
            diagnostic.reason = reason
        logger.warning("Local PR repair admission deferred for {}#{} ({}): {}", request.repository, request.pr_number, request.kind.value, reason)
        return None

    if not request.backend_name:
        return refuse("No local PR repair backend is configured")
    if request.head_repository != request.repository or request.base_repository != request.repository:
        return refuse("PR head/base repository does not match the local repair repository")
    try:
        ManagedImplementationContracts(github_client).resolve_repair(request.repository, request.pr_number, request.adopted_specification_id)
        metadata = github_client.get_pull_request_metadata_strict(request.repository, request.pr_number)
        head = metadata.get("head") or {}
        base = metadata.get("base") or {}
        live_head_repo = str((head.get("repo") or {}).get("full_name") or "")
        live_base_repo = str((base.get("repo") or {}).get("full_name") or "")
        exact = str(head.get("ref") or "") == request.head_ref and str(head.get("sha") or "") == request.head_sha and live_head_repo == request.head_repository and str(base.get("ref") or "") == request.base_ref and live_base_repo == request.base_repository
        opened = str(metadata.get("state") or "").lower() == "open"
        unmerged = not bool(metadata.get("merged") or metadata.get("merged_at"))
        if exact and opened and unmerged:
            live_base = github_client.get_branch_tip_sha_strict(live_base_repo, request.base_ref) if request.kind is RepairKind.MERGE_CONFLICT else str(base.get("sha") or base.get("identity") or "")
            exact = live_base == request.base_identity
        locally_routed = owner_admission(request, metadata)
    except Exception as exc:
        return refuse(f"PR metadata or owner verification is unavailable ({type(exc).__name__})")

    if not opened or not unmerged:
        return refuse("PR is closed or already merged")
    if not exact:
        return refuse("PR head/base identity changed before admission")
    if not locally_routed:
        return refuse("Local repair ownership or repair allowance does not permit admission")

    failed: tuple[str, ...] = ()
    complete_failure = False
    if request.kind is RepairKind.CI_FAILURE:
        if ci_authority is None or not ci_authority.allowed or ci_authority.snapshot is None:
            return refuse("Complete current-head CI failure authority is unavailable")
        if request.recovered_origin.startswith("cloud-publication:"):
            subject = ci_authority.snapshot.subject
            if (subject.repository, subject.pr_number, subject.head_sha) != (request.repository, request.pr_number, ci_authority.head_sha):
                return refuse("CI evidence does not identify this PR and tested revision")
        elif ci_authority.head_sha != request.head_sha:
            return refuse("Complete current-head CI failure authority is unavailable")
        complete_failure, _ = evaluate_ci_repair_snapshot(ci_authority.snapshot)
        failed = ci_authority.failure_identities
        if not complete_failure or not failed:
            return refuse("CI snapshot does not establish a complete terminal failure")
    elif request.kind is RepairKind.MERGE_CONFLICT:
        # Conflict eligibility must come from the caller's final authoritative
        # mergeability/remediation read; CI emptiness is intentionally ignored.
        if not conflict_eligible:
            return refuse("Current merge-conflict eligibility is unavailable")
    else:
        return refuse("Unsupported local PR repair kind")

    kind = LocalJobKind.PR_CI_FAILURE if request.kind is RepairKind.CI_FAILURE else LocalJobKind.PR_MERGE_CONFLICT
    captured = asdict(request)
    if not request.recovered_origin:
        captured.pop("recovered_origin")
    if not request.adopted_specification_id:
        captured.pop("adopted_specification_id")
    payload = json.dumps(captured, sort_keys=True, separators=(",", ":"), default=lambda value: value.value)
    offer = LocalJobOffer(
        kind,
        request.repository,
        request.pr_number,
        request.upstream_attempt,
        request.backend_name,
        payload,
        request.implementation_execution_id,
        implementation_target_branch=request.base_ref if opensandbox_route else "main",
        adopted_specification_id=request.adopted_specification_id,
        opensandbox_route=opensandbox_route,
    )
    admission = PRRepairAdmission(
        request.head_repository,
        request.head_ref,
        request.head_sha,
        request.base_repository,
        request.base_ref,
        request.base_identity,
        request.kind.value,
        request.source_evidence_identity,
        request.upstream_incarnation,
        failed,
        opened and exact,
        unmerged,
        locally_routed,
        locally_routed,
        conflict_eligible,
        complete_failure,
    )
    try:
        job = (store or LocalJobStore()).offer_pr_repair(offer, admission, repair_store)
    except LocalPRRepairEvidenceConsumed as exc:
        return refuse(str(exc))
    if job is None:
        return refuse("Local repair persistence or competing edit ownership prevented admission")
    return job


def local_pr_repair_evidence_identity(
    source_identity: str,
    head_sha: str,
    base_identity: str,
    kind: RepairKind,
    failed_check_identities: tuple[str, ...] = (),
) -> str:
    """Build the stable identity required by :func:`offer_local_pr_repair_job`."""
    return _evidence_identity((source_identity, head_sha, base_identity, kind.value, *failed_check_identities))
