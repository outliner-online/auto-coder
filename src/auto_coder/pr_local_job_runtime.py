"""Production composition for durable pull-request local jobs."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from .local_conflict_repair_job import EditorFactory, LocalConflictRepairJobAdapter, build_conflict_editor
from .local_job_handoff import LocalJobKind, LocalJobRecord, LocalJobStore
from .local_job_runner import LocalJobDomainAdapter
from .pr_automation_guard import assess_pr_automation
from .pr_correction_job import PRCorrectionJobAdapter, build_captured_executor
from .pr_repair_workspace import PRRepairResultManifest, PRRepairSource, PRRepairWorkspaceProducer


def read_conflict_repair_metadata(github_client: Any, repository: str, number: int) -> dict[str, Any]:
    metadata = github_client.get_pull_request_metadata_strict(repository, number)
    base = metadata.get("base") or {}
    base_repository = (base.get("repo") or {}).get("full_name")
    branch = base.get("ref")
    tip = ""
    if base_repository == repository and branch and str(metadata.get("state") or "").lower() == "open" and not (metadata.get("merged") or metadata.get("merged_at")):
        tip = github_client.get_branch_tip_sha_strict(base_repository, branch)
    return {**metadata, "base": {**base, "sha": tip, "identity": tip}}


def build_pr_repair_finalizer(
    github_client: Any,
    store: LocalJobStore,
    wake: Callable[[str, int, str], bool],
    implementation_slots: Any | None = None,
):
    """Compose the exact-head publisher from production GitHub and wake ports."""
    from .pr_repair_finalizer import PRRepairJobFinalizer, PRRepairTargetObservation

    def observe(repository: str, number: int, *, conflict: bool = False) -> PRRepairTargetObservation:
        metadata = read_conflict_repair_metadata(github_client, repository, number) if conflict else github_client.get_pull_request_metadata_strict(repository, number)
        return target(repository, number, metadata)

    def session_target(job: LocalJobRecord, manifest: PRRepairResultManifest, expected: str) -> PRRepairTargetObservation:
        from .managed_implementation_contract import ManagedImplementationContracts
        from .opensandbox_ci_repair import original_publication, require_session_target
        from .operator_followup import pr_resubmission_input, pr_resubmission_owner

        ManagedImplementationContracts(github_client).resolve_repair(job.repository, job.target_number, job.adopted_specification_id)
        retry = pr_resubmission_input(job)
        if retry is not None:
            metadata = github_client.get_pull_request_metadata_strict(job.repository, job.target_number)
            if pr_resubmission_owner(store, github_client, job.repository, job.target_number, metadata) != retry.publication_owner:
                raise ValueError("PR repair publication owner changed after resubmission")
            return target(job.repository, job.target_number, metadata)
        publication = original_publication(store, job, manifest.head_repository, manifest.head_ref)
        conflict = job.kind is LocalJobKind.PR_MERGE_CONFLICT
        metadata = require_session_target(github_client, job, publication, expected, None if conflict else manifest.base_sha, conflict_store=store if conflict else None)
        return target(job.repository, job.target_number, metadata)

    def target(repository: str, number: int, metadata: dict) -> PRRepairTargetObservation:
        head = metadata.get("head") or {}
        base = metadata.get("base") or {}
        return PRRepairTargetObservation(
            repository,
            number,
            str((head.get("repo") or {}).get("full_name") or ""),
            str(head.get("ref") or ""),
            str(head.get("sha") or ""),
            str((base.get("repo") or {}).get("full_name") or ""),
            str(base.get("ref") or ""),
            str(base.get("sha") or base.get("identity") or ""),
            str(metadata.get("state") or "").lower() == "open",
            bool(metadata.get("merged") or metadata.get("merged_at")),
            True,
        )

    finish_execution = None
    if implementation_slots is not None:
        finish_execution = lambda record: implementation_slots.finish_execution_by_id(record.implementation_execution_id)
    return PRRepairJobFinalizer(
        store,
        observe,
        wake,
        observe_conflict_target=lambda repository, number: observe(repository, number, conflict=True),
        finish_execution=finish_execution,
        session_target=session_target,
        new_effect_authorizer=lambda repository, number: assess_pr_automation(github_client, repository, number),
    )


def build_pr_local_job_adapters(
    github_client: Any,
    config: Any,
    store: LocalJobStore,
    *,
    repository_path: Path | None = None,
    conflict_editor_factory: EditorFactory = build_conflict_editor,
    conflict_workspace_producer: PRRepairWorkspaceProducer | None = None,
) -> dict[LocalJobKind, LocalJobDomainAdapter]:
    """Register every PR job kind executed by the production daemon."""
    from .ci_repair_authority import current_ci_failure_authority
    from .cloud_manager import CloudManager
    from .codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository
    from .local_ci_repair_job import LocalCIRepairJobPorts, build_local_ci_repair_job_adapter
    from .opensandbox_ci_repair import original_publication, require_session_ownership
    from .opensandbox_issue import OPENSANDBOX_PROVIDER, opensandbox_conflict_blocked
    from .operator_followup import pr_resubmission_input, pr_resubmission_owner
    from .pr_processor import (
        ReviewRepairRouteDisposition,
        _has_local_implementation_origin,
        _is_codex_or_claude_pr,
        _is_dependabot_pr,
        _is_dependency_bot_login,
        _is_feature_slotless_dependabot_pr,
        _is_local_llm_pr,
        _select_recovered_review_repair_route,
        build_durable_ci_correction,
    )
    from .pr_repair_guard import check_pr_repair_exhaustion
    from .utils import get_pr_author_login

    def explicit_local_checkout(job: Any) -> bool:
        try:
            payload = json.loads(job.invocation_input)
        except (TypeError, ValueError):
            return False
        return isinstance(payload, dict) and payload.get("explicit_local_checkout") is True

    def participating_dependabot(job: Any, metadata: dict[str, Any]) -> bool:
        return _is_feature_slotless_dependabot_pr(metadata) and store.get_dependabot_repair_participation_strict(job.repository, job.target_number) is not None

    def ci_route(job: Any, metadata: dict[str, Any]) -> bool:
        if not assess_pr_automation(github_client, job.repository, job.target_number).allowed:
            return False
        retry = pr_resubmission_input(job)
        if retry is not None:
            return pr_resubmission_owner(store, github_client, job.repository, job.target_number, metadata) == retry.publication_owner
        publication = _select_recovered_review_repair_route(job.repository, {"number": job.target_number, **metadata}, github_client, None, ci=True)
        origin = json.loads(job.invocation_input).get("recovered_origin", "")
        if publication.disposition in (ReviewRepairRouteDisposition.CONFLICT, ReviewRepairRouteDisposition.UNAVAILABLE) or publication.recovered_origin != origin or (origin and publication.backend_name != job.backend_name):
            return False
        if (publication.backend_name == OPENSANDBOX_PROVIDER) != (job.backend_name == OPENSANDBOX_PROVIDER):
            return False
        if explicit_local_checkout(job):
            return True

        # The strict REST reader validates the PR number, not the author.
        # An alias must never replace a missing or contradictory live login.
        user = metadata.get("user")
        if not isinstance(user, dict):
            return False
        login = user.get("login")
        if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\[bot\])?", login, re.ASCII | re.IGNORECASE):
            return False
        login = login.lower()
        if (get_pr_author_login(metadata) or "").lower() != login:
            return False
        if participating_dependabot(job, metadata):
            return True
        if not login.endswith("[bot]"):
            return user.get("type", "User") == "User" and _is_local_llm_pr(metadata)

        # Require the live bot account ID, never a fallback author_id.
        account_id = user.get("id")
        if type(account_id) is not int or account_id <= 0 or _is_dependency_bot_login(login):
            return False
        if not _has_local_implementation_origin(metadata) or _is_codex_or_claude_pr(metadata):
            return False
        identity = github_client.get_authenticated_controller_identity(job.repository)
        if identity is None or not identity.login or identity.account_id is None:
            return False
        return _is_local_llm_pr(metadata, identity)

    def conflict_route(job: Any, metadata: dict[str, Any]) -> bool:
        if job.backend_name == OPENSANDBOX_PROVIDER:
            head = metadata["head"]
            publication = original_publication(store, job, head["repo"]["full_name"], head["ref"])
            require_session_ownership(github_client, publication, job.adopted_specification_id, metadata, conflict_store=store)
        elif opensandbox_conflict_blocked(job.repository, job.target_number, store):
            return False
        participating = participating_dependabot(job, metadata)
        return participating or not (_is_codex_or_claude_pr(metadata) or _is_dependabot_pr(metadata))

    def conflict_authority(job: Any, _metadata: dict[str, Any]) -> bool:
        """Refresh every revocable execution-time conflict authority."""
        try:
            if not assess_pr_automation(github_client, job.repository, job.target_number).allowed:
                return False
            if not bool(config.ENABLE_MERGEABILITY_REMEDIATION):
                return False
            exhaustion = check_pr_repair_exhaustion(job.repository, job.target_number, require_authoritative_snapshot=True)
            if exhaustion is not None and exhaustion.is_exhausted:
                return False
            if CloudManager(job.repository).read_bindings_strict().get(str(job.target_number)) is not None:
                return False
            attribution = CodexPrAttributionRepository(job.repository).get(job.target_number)
            return attribution.disposition is AttributionDisposition.UNRESOLVED
        except Exception:
            return False

    conflict = LocalConflictRepairJobAdapter(
        store,
        PRRepairSource((repository_path or Path.cwd()).resolve()),
        # Resolve the strict reader only when a conflict job actually runs.
        # Lightweight engine embeddings that never admit PR repair jobs are
        # not required to implement that production GitHub capability.
        lambda repository, number: read_conflict_repair_metadata(github_client, repository, number),
        conflict_route,
        conflict_authority,
        conflict_editor_factory,
        workspace_producer=conflict_workspace_producer,
        github=github_client,
    )
    ci_ports = LocalCIRepairJobPorts(
        source=lambda _job: PRRepairSource(repository_path or Path.cwd()),
        github_client=lambda _job: github_client,
        authority=lambda client, repository, number, head: current_ci_failure_authority(client, repository, number, head, recovery_policies=getattr(config, "CI_CANCELLATION_RECOVERY", ())),
        local_route=ci_route,
        correction=lambda job, prepared: build_durable_ci_correction(job, prepared, github_client, config),
    )
    return {
        LocalJobKind.PR_REVIEW_CORRECTION: PRCorrectionJobAdapter(github_client, build_captured_executor, store),
        LocalJobKind.PR_MERGE_CONFLICT: conflict,
        LocalJobKind.PR_CI_FAILURE: build_local_ci_repair_job_adapter(store, ci_ports),
    }
