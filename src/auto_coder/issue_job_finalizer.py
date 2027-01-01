"""Crash-safe publication of completed local Issue implementation jobs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping, Optional, TypeGuard

from .checkout_lock import checkout_lock
from .git_branch import git_commit_with_retry
from .git_commit import git_push
from .implementation_slots import ImplementationOwner, ImplementationSlotRepository
from .issue_destination import implementation_branch, require_pr_destination
from .issue_job_workspace import IssueJobWorkspaceProducer
from .issue_publication_recovery import IssuePublicationRecovery, recovery_evidence, retained_recovery, validate_publication_receipts, validate_recovery, validate_request
from .local_job_handoff import (
    InvocationOutcome,
    LocalJobClaim,
    LocalJobEffect,
    LocalJobKind,
    LocalJobRecord,
    LocalJobState,
    LocalJobStore,
    default_local_job_db_path,
)
from .opensandbox_issue import OPENSANDBOX_DURABLE_OUTPUT, OPENSANDBOX_PROVIDER, OpenSandboxIssueError
from .opensandbox_issue import _Broker as OpenSandboxBroker
from .opensandbox_issue import require_job_route, retained_issue_handoff
from .opensandbox_session_binding import SessionPublication
from .specification_repository import SpecificationPairStore, specification_pair_identity
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowBindingResult, WorkflowPrBindingRepository, WorkflowPrPurpose

if TYPE_CHECKING:
    from .managed_implementation_contract import ManagedImplementationContract


class PublicationPendingReason(str, Enum):
    REMOTE_HEAD_CONFLICT = "remote_head_conflict"
    RECOVERY_UNAVAILABLE = "recovery_unavailable"


@dataclass(frozen=True)
class IssuePublicationResult:
    job_id: str
    disposition: str
    pr_number: Optional[int] = None
    diagnostic: str = ""
    verification_id: str = ""
    pending_reason: Optional[PublicationPendingReason] = None


@dataclass(frozen=True)
class _CreateRetry:
    job: LocalJobRecord
    head: str
    operator: str


class PrCreationDefinitelyUnsent(RuntimeError):
    """The publisher failed before entering the GitHub create operation."""


@dataclass(frozen=True)
class PrCreationEvidence:
    """Attempt-specific evidence returned by the production publisher."""

    disposition: str
    diagnostic: str = ""
    pr_number: Optional[int] = None
    dispatch_diagnostic: str = ""


def is_attributable_pr_number(number: object) -> TypeGuard[int]:
    return isinstance(number, int) and not isinstance(number, bool) and number > 0


def _opensandbox_durable_result(manifest: Mapping[str, object], backend_name: str) -> bool:
    legacy_receipt = backend_name == OPENSANDBOX_PROVIDER and manifest.get("output") == OPENSANDBOX_DURABLE_OUTPUT
    return manifest.get("opensandbox_durable_session", legacy_receipt) is True


def publication_attempt_marker(publication_attempt: str) -> str:
    """Return the opaque marker that binds a create payload to its reservation."""
    digest = hashlib.sha256(publication_attempt.encode("utf-8")).hexdigest()
    return f"<!-- auto-coder-publication-attempt:v1:{digest} -->"


class IssueJobFinalizer:
    """Consume exact completed artifacts and checkpoint every external effect."""

    def __init__(
        self,
        store: LocalJobStore,
        slots: ImplementationSlotRepository,
        lookup_pr: Callable[[str, str], Optional[Mapping[str, object]]],
        create_pr: Callable[..., object],
        *,
        specification_repository: str = "",
        specification_branch: str = "",
        github=None,
    ) -> None:
        self._github = github
        self._store = store
        self._slots = slots
        self._lookup_pr = lookup_pr
        self._create_pr = create_pr
        self._specification_repository = specification_repository
        self._specification_branch = specification_branch

    @staticmethod
    def _git(workspace: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=workspace, capture_output=True, text=True)

    def _followup_source_changed(self, record: LocalJobRecord) -> bool:
        # Fence new effects only. Already dispatched effects still need reconciliation.
        if not record.cloud_predecessor:
            return False
        target = "refs/heads/" + record.implementation_target_branch
        tip = self._git(Path(record.workspace_path), "ls-remote", "--refs", "origin", target)
        return tip.returncode != 0 or tip.stdout.splitlines() != [f"{record.source_commit}\t{target}"]

    @staticmethod
    def _claim(record: LocalJobRecord) -> LocalJobClaim:
        # Downstream ownership retains the runner incarnation; it is not a new
        # execution claim and therefore must never mint a replacement identity.
        return LocalJobClaim(record, True)

    def _binding_store(self, repository: str) -> WorkflowPrBindingRepository:
        """Keep an injected/local job store's effects inside its state root.

        Production uses the repository-scoped default ledger.  Tests and
        isolated controller instances commonly provide a non-default SQLite
        store; coupling that job envelope to the process user's global ledger
        leaks PR identities between otherwise independent operational stores.
        """
        return self.publication_ledger(repository, self._store)

    @staticmethod
    def publication_ledger(repository: str, store: LocalJobStore) -> WorkflowPrBindingRepository:
        if store.path == default_local_job_db_path():
            return WorkflowPrBindingRepository(repository)
        return WorkflowPrBindingRepository(repository, store.path.parent / "workflow-pr-bindings" / repository / "workflow_pr_bindings.json")

    def resume_all(self, repository: str) -> tuple[IssuePublicationResult, ...]:
        results = []
        for record in self._store.discover_unsettled():
            if (
                record.repository == repository
                and record.kind is LocalJobKind.ISSUE_IMPLEMENTATION
                and record.state
                in {
                    LocalJobState.RESULT_RECORDED,
                    LocalJobState.DOWNSTREAM_EFFECTS_PENDING,
                }
            ):
                results.append(self.finalize(record.job_id))
        for retained in self._store.settled_no_change_handoffs(repository):
            results.append(self.finalize(retained.job_id))
        return tuple(results)

    def recover_manual_publication(self, request: IssuePublicationRecovery) -> IssuePublicationResult:
        """Authorize one exact recovery through the authenticated operator route."""
        try:
            operator = self._github.issue_publication_operator_strict(request.repository)
            if not isinstance(operator, str) or not operator:
                raise ValueError("Authenticated operator identity is unavailable")
            result = self._finalize(request.job_id, _recovery=request, _operator=operator)
            return replace(result, pending_reason=PublicationPendingReason.RECOVERY_UNAVAILABLE) if result.disposition != "published" and result.pending_reason is None else result
        except Exception as exc:
            return IssuePublicationResult(request.job_id, "pending", diagnostic=f"Manual publication recovery refused: {exc}", pending_reason=PublicationPendingReason.RECOVERY_UNAVAILABLE)

    def retry_pr_creation(self, job: LocalJobRecord, expected_head: str, operator_client) -> IssuePublicationResult:
        """An authenticated invocation grants one send, never a replayable permission."""
        from .util.gh_cache import authenticated_publication

        try:
            operator = operator_client.issue_publication_operator_strict(job.repository)
            if not isinstance(operator, str) or not operator.strip():
                raise ValueError("Authenticated operator identity is unavailable")
            with authenticated_publication():
                return self._finalize(job.job_id, retry=_CreateRetry(job, expected_head, operator))
        except Exception as exc:
            return IssuePublicationResult(job.job_id, "pending", diagnostic=f"PR creation retry deferred: {exc}", pending_reason=PublicationPendingReason.RECOVERY_UNAVAILABLE)

    def finalize(self, job_id: str) -> IssuePublicationResult:
        try:
            return self._finalize(job_id)
        except Exception as exc:
            return IssuePublicationResult(job_id, "pending", diagnostic=f"Publication evidence unavailable: {exc}", pending_reason=PublicationPendingReason.RECOVERY_UNAVAILABLE)

    def _finalize(self, job_id: str, *, _recovery: Optional[IssuePublicationRecovery] = None, _operator: str = "", retry: Optional[_CreateRetry] = None) -> IssuePublicationResult:
        record = self._store.get(job_id)
        if record is not None and record.kind is LocalJobKind.ISSUE_IMPLEMENTATION and (not record.adopted_specification_id or not record.specification_pair_identity):
            return IssuePublicationResult(job_id, "pending", diagnostic="Historical Issue job has no admitted specification and repository pair")
        if record is not None and record.workspace_path:
            from .local_job_workspace_cleanup import workspace_reclamation_lock
            from .runtime_locks import ensure_lock_directory, file_lock

            release_lock = workspace_reclamation_lock(self._store, record)
            ensure_lock_directory(release_lock)
            with file_lock(release_lock):
                current = self._store.get(job_id)
                if current is None or current.kind is not LocalJobKind.ISSUE_IMPLEMENTATION or current.execution_incarnation != record.execution_incarnation:
                    return IssuePublicationResult(job_id, "rejected", diagnostic="job authority changed before finalization")
                if current.adopted_specification_id and _recovery is None and retry is None:
                    resumed = self._managed_no_change(current)
                    if resumed is not None:
                        return resumed
                if current.state is not LocalJobState.SETTLED:
                    with checkout_lock(current.workspace_path):
                        return self._finalize_locked(job_id, recovery=_recovery, operator=_operator, retry=retry)
                return self._finalize_locked(job_id, recovery=_recovery, operator=_operator, retry=retry)
        if record is not None and record.adopted_specification_id and _recovery is None and retry is None:
            resumed = self._managed_no_change(record)
            if resumed is not None:
                return resumed
        return self._finalize_locked(job_id, recovery=_recovery, operator=_operator, retry=retry)

    def _managed_no_change(self, record: LocalJobRecord, *, authenticated: bool = False) -> IssuePublicationResult | None:
        from .managed_no_change import managed_no_change, no_change_identity

        if record.kind is not LocalJobKind.ISSUE_IMPLEMENTATION or record.invocation_outcome is not InvocationOutcome.COMPLETED or record.state not in {LocalJobState.RESULT_RECORDED, LocalJobState.DOWNSTREAM_EFFECTS_PENDING, LocalJobState.SETTLED}:
            return None
        try:
            occurrence = ("local-job", record.job_id, record.execution_incarnation)
            key = no_change_identity(record.repository, record.target_number, record.adopted_specification_id, occurrence)
            service = managed_no_change(self._github, Path(record.workspace_path) if record.workspace_path else None)
            row = service.get(key)
            historic = ""
            if row is not None and record.state is LocalJobState.SETTLED and record.diagnostic == "no_change":
                for name in ("commit", "publication"):
                    effect = self._store.get_effect_strict(record.job_id, record.execution_incarnation, name)
                    if effect is None or effect.state != "skipped":
                        raise ValueError("Settled no-change job lacks its skipped publication receipts")
            if not authenticated and row is None:
                historic = self._completed_evidence(record, "product_verification")
                if not historic and record.state is not LocalJobState.SETTLED:
                    return None
                if record.state is LocalJobState.SETTLED and record.diagnostic != "no_change":
                    return None
                effects = [self._store.get_effect_strict(record.job_id, record.execution_incarnation, name) for name in ("commit", "publication")]
                if record.state is LocalJobState.SETTLED and not all(effect and effect.state == "skipped" for effect in effects):
                    raise ValueError("Historical no-change job lacks its skipped publication receipts")
                if any(effect and effect.state not in {"pending", "skipped"} for effect in effects) or not service.verifier.historical_no_change(historic, record.repository, record.target_number, record.adopted_specification_id, record.source_commit):
                    raise ValueError("Historical no-change job has no matching authenticated verification")
            artifact = self._store.get_result_artifact(record.result_reference)
            if not artifact or (artifact.job_id, artifact.execution_incarnation, artifact.outcome) != (record.job_id, record.execution_incarnation, InvocationOutcome.COMPLETED):
                raise ValueError("The exact no-change result artifact is unavailable")
            row = service.begin(record.repository, record.target_number, record.adopted_specification_id, record.specification_pair_identity, record.source_commit, occurrence, historical_verification=historic)
            result = service.advance(row.id)
            if result.status not in {"delivered", "superseded"}:
                return IssuePublicationResult(record.job_id, "pending", diagnostic=result.reason)
            delivered = result.status == "delivered"
            if record.state is LocalJobState.SETTLED:
                if record.diagnostic == "no_change" and not self._store.acknowledge_settled_no_change(record, row.id):
                    raise ValueError("Cannot checkpoint the reconciled historical no-change disposition")
            else:
                claim = self._claim(record)
                if record.state is LocalJobState.RESULT_RECORDED and not self._store.mark_downstream_pending(claim, executor_token=record.runner_owner):
                    raise ValueError("Cannot retain the ordered no-change handoff")
                if delivered and not self._store.record_effect(claim, "product_verification", "completed", result.verification_id):
                    raise ValueError("No-change verification checkpoint failed")
                for name in ("commit", "publication"):
                    if not self._store.record_effect(claim, name, "skipped", "Authenticated no-change result"):
                        raise ValueError(f"No-change {name} checkpoint failed")
                if not self._store.record_effect(claim, "no_change_order", "completed", row.id) or not self._store.settle(claim, "no_change" if delivered else "superseded_no_change"):
                    raise ValueError("Cannot settle the ordered no-change job")
            self._finish_execution(record)
            return IssuePublicationResult(record.job_id, "no_change" if delivered else "superseded", verification_id=result.verification_id if delivered else "", diagnostic=result.reason)
        except Exception as exc:
            return IssuePublicationResult(record.job_id, "pending", diagnostic=f"No-change delivery is pending: {exc}")

    def _finalize_locked(self, job_id: str, *, recovery: Optional[IssuePublicationRecovery] = None, operator: str = "", retry: Optional[_CreateRetry] = None) -> IssuePublicationResult:
        """Finalize while excluding concurrent consumers of the job workspace."""
        record = self._store.get(job_id)
        if record is None or record.kind is not LocalJobKind.ISSUE_IMPLEMENTATION:
            return IssuePublicationResult(job_id, "rejected", diagnostic="missing or non-Issue job")
        claim = self._claim(record)
        if retry is not None:
            self._require_retry_authority(record, retry)
        if recovery is not None:
            if record.invocation_outcome is not InvocationOutcome.COMPLETED:
                return IssuePublicationResult(job_id, "pending", diagnostic="Recovery requires a completed implementation result")
            commit_receipt = self._store.get_effect_strict(job_id, record.execution_incarnation, "commit")
            validate_request(record, commit_receipt.evidence if commit_receipt is not None and commit_receipt.state == "completed" else "", recovery)
        if record.state not in {LocalJobState.RESULT_RECORDED, LocalJobState.DOWNSTREAM_EFFECTS_PENDING, LocalJobState.SETTLED}:
            return IssuePublicationResult(job_id, "pending", diagnostic=f"job state is {record.state.value}")
        artifact = self._store.get_result_artifact(record.result_reference)
        if artifact is None or record.invocation_outcome is None or artifact.job_id != record.job_id or artifact.execution_incarnation != record.execution_incarnation or artifact.outcome != record.invocation_outcome:
            return IssuePublicationResult(job_id, "pending", diagnostic="exact result artifact is unavailable")

        if record.state is LocalJobState.SETTLED:
            if record.invocation_outcome is not InvocationOutcome.COMPLETED:
                return IssuePublicationResult(job_id, record.invocation_outcome.value)
            publication = self._store.get_effect(job_id, record.execution_incarnation, "publication")
            commit_receipt = self._store.get_effect(job_id, record.execution_incarnation, "commit")
            if record.diagnostic == "no_change" and publication is not None and publication.state == "skipped" and commit_receipt is not None and commit_receipt.state == "skipped":
                verification_id = self._completed_evidence(record, "product_verification")
                if record.adopted_specification_id and not verification_id:
                    return IssuePublicationResult(job_id, "pending", diagnostic="No-change job has no retained adopted requirement verification")
                return IssuePublicationResult(job_id, "no_change", verification_id=verification_id)
            pr_reference = self._completed_evidence(record, "pr")
            commit = self._completed_evidence(record, "commit")
            recovery_receipt = self._store.get_effect_strict(job_id, record.execution_incarnation, "operator_recovery")
            recovered = recovery_receipt is not None and recovery_receipt.state == "completed"
            if recovery_receipt is not None:
                saved_request, _ = retained_recovery(record, commit, recovery_receipt.evidence)
                validate_publication_receipts(self._store, record, saved_request.pr_number)
                if str(saved_request.pr_number) != pr_reference or (recovery is not None and recovery != saved_request):
                    return IssuePublicationResult(job_id, "pending", diagnostic="Settled recovery contradicts exact authorization")
            elif recovery is not None:
                return IssuePublicationResult(job_id, "pending", diagnostic="Settled job has no manual recovery authorization")
            if pr_reference.isdigit() and int(pr_reference) > 0 and record.diagnostic == f"pr:{pr_reference}" and self._completed_evidence(record, "association") == pr_reference and commit and (self._completed_evidence(record, "push") == commit or recovered):
                return IssuePublicationResult(job_id, "published", pr_number=int(pr_reference))
            return IssuePublicationResult(job_id, "pending", diagnostic="settled job has no confirmed publication receipt")

        if record.invocation_outcome is not InvocationOutcome.COMPLETED:
            if record.state is LocalJobState.RESULT_RECORDED and not self._store.mark_downstream_pending(
                claim,
                executor_token=record.runner_owner,
            ):
                return IssuePublicationResult(job_id, "pending", diagnostic="could not checkpoint disposition")
            refreshed = self._store.get(job_id)
            if refreshed is None or not self._store.settle(self._claim(refreshed), record.diagnostic or record.invocation_outcome.value):
                return IssuePublicationResult(job_id, "pending", diagnostic="could not settle unsuccessful result")
            self._finish_execution(refreshed)
            return IssuePublicationResult(job_id, record.invocation_outcome.value)

        try:
            specification_pair = SpecificationPairStore().read(
                record.repository,
                record.target_number,
                record.upstream_attempt,
            )
        except ValueError as exc:
            return IssuePublicationResult(job_id, "pending", diagnostic=f"recorded specification repository pair conflicts with active work: {exc}")
        if specification_pair is None:
            return IssuePublicationResult(
                job_id,
                "pending",
                diagnostic=f"recorded specification repository pair is missing for {record.repository}#{record.target_number}; publication is deferred",
            )
        if not record.specification_pair_identity or specification_pair_identity(specification_pair) != record.specification_pair_identity:
            return IssuePublicationResult(
                job_id,
                "pending",
                diagnostic="recorded specification repository pair conflicts with the exact pair admitted for the durable job; publication is deferred",
            )
        try:
            expected_branch = implementation_branch(specification_pair.implementation, record.target_number, known_explicit=record.explicit_destination)
        except ValueError as exc:
            return IssuePublicationResult(job_id, "pending", diagnostic=str(exc))
        if specification_pair.implementation.canonical_name.casefold() != record.repository.casefold() or expected_branch != record.implementation_target_branch:
            return IssuePublicationResult(
                job_id,
                "pending",
                diagnostic="recorded specification repository pair conflicts with the durable implementation target; publication is deferred",
            )

        from .managed_implementation_handoff import current_job_contract

        try:
            managed_contract = current_job_contract(self._github, record)
        except Exception as exc:
            return IssuePublicationResult(job_id, "pending", diagnostic=f"Cannot verify this job's adopted specification: {exc}")

        owner = ImplementationOwner("issue", record.target_number)
        if not record.owner_incarnation or self._slots.owner_incarnation(owner) != record.owner_incarnation or self._slots.implementation_generation(owner) != record.owner_generation:
            return IssuePublicationResult(job_id, "pending", diagnostic="exact implementation owner is no longer current")

        try:
            manifest = json.loads(artifact.output)
        except (TypeError, json.JSONDecodeError):
            return IssuePublicationResult(job_id, "pending", diagnostic="result manifest is unreadable")
        if record.opensandbox_route or _opensandbox_durable_result(manifest, record.backend_name):
            try:
                handoff = retained_issue_handoff(record)
                if handoff is None or handoff.provider != OPENSANDBOX_PROVIDER:
                    raise OpenSandboxIssueError("OpenSandbox result lost its admitted provider")
                require_job_route(record)
                if record.opensandbox_route and (not _opensandbox_durable_result(manifest, record.backend_name) or recovery is not None):
                    raise OpenSandboxIssueError("Continuous OpenSandbox requires normal durable publication")
            except OpenSandboxIssueError as exc:
                return IssuePublicationResult(job_id, "pending", diagnostic=str(exc))
        workspace = Path(record.workspace_path)
        if record.explicit_destination and manifest.get("source_ref") != record.source_ref:
            return IssuePublicationResult(job_id, "pending", diagnostic="Result source provenance contradicts the retained workspace ref")
        if (
            not workspace.is_absolute()
            or str(manifest.get("workspace", "")) != str(workspace)
            or manifest.get("source_commit") != record.source_commit
            or manifest.get("work_branch") != record.work_branch
            or not isinstance(manifest.get("changed_files"), dict)
            or not isinstance(manifest.get("workspace_files"), dict)
        ):
            return IssuePublicationResult(job_id, "pending", diagnostic="result manifest contradicts job authority")
        try:
            actual_files = {relative: {"checksum": identity.checksum, "mode": identity.mode, "symlink": identity.symlink} for relative, identity in IssueJobWorkspaceProducer.working_file_identities(workspace).items()}
        except (OSError, RuntimeError, subprocess.CalledProcessError):
            return IssuePublicationResult(job_id, "pending", diagnostic="retained workspace cannot be verified")
        if actual_files != manifest["workspace_files"]:
            return IssuePublicationResult(job_id, "pending", diagnostic="retained workspace differs from the confirmed result")
        for relative, expected in manifest["changed_files"].items():
            if not isinstance(relative, str) or Path(relative).is_absolute() or ".." in Path(relative).parts:
                return IssuePublicationResult(job_id, "pending", diagnostic="result manifest contains an unsafe path")
            path = workspace / relative
            if expected is None:
                if path.exists() or path.is_symlink():
                    return IssuePublicationResult(job_id, "pending", diagnostic="retained workspace differs from the confirmed result")
                continue
            if not isinstance(expected, dict) or not (path.exists() or path.is_symlink()):
                return IssuePublicationResult(job_id, "pending", diagnostic="retained workspace differs from the confirmed result")
            contents = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
            if hashlib.sha256(contents).hexdigest() != expected.get("checksum"):
                return IssuePublicationResult(job_id, "pending", diagnostic="retained workspace differs from the confirmed result")
        branch = self._git(workspace, "branch", "--show-current")
        head = self._git(workspace, "rev-parse", "HEAD")
        remote = self._git(workspace, "remote", "get-url", "origin")
        ancestry = self._git(workspace, "merge-base", "--is-ancestor", record.source_commit, "HEAD")
        if branch.returncode or branch.stdout.strip() != record.work_branch or head.returncode or ancestry.returncode or remote.returncode or remote.stdout.strip() != record.publication_remote:
            return IssuePublicationResult(job_id, "pending", diagnostic="retained workspace no longer has the authorized branch history")
        IssueJobWorkspaceProducer.require_live_target(record)

        if record.state is LocalJobState.RESULT_RECORDED:
            if not self._store.mark_downstream_pending(claim, executor_token=record.runner_owner):
                return IssuePublicationResult(job_id, "pending", diagnostic="could not transfer result to finalization")
            record = self._store.get(job_id) or record
            claim = self._claim(record)

        recovery_receipt = self._store.get_effect_strict(job_id, record.execution_incarnation, "operator_recovery")
        commit_effect = self._store.get_effect_strict(job_id, record.execution_incarnation, "commit")
        commit_sha = commit_effect.evidence if commit_effect is not None and commit_effect.state == "completed" else ""
        if commit_sha and head.stdout.strip() != commit_sha:
            return IssuePublicationResult(job_id, "pending", diagnostic="checkpointed commit is no longer the workspace HEAD")
        if retry is not None:
            # Never enter commit or push recovery, even if the remote ref disappeared.
            if commit_sha != retry.head or recovery_receipt is not None:
                raise ValueError("The retained publication checkpoints changed")
            self._require_remote_head(record, retry.head)
            self._record_retry_request(claim, retry)
            return self._associate_pr(claim, manifest, managed_contract, owner, retry=retry)
        if not commit_sha:
            if recovery is not None or recovery_receipt is not None:
                return IssuePublicationResult(job_id, "pending", diagnostic="Recovery requires the retained completed commit checkpoint")
            if self._followup_source_changed(record):
                return IssuePublicationResult(job_id, "pending", diagnostic="Cloud follow-up source changed or unavailable")
            # Publish tracked paths and ordinary untracked source only. Cache
            # output excluded from result verification cannot enter the commit.
            tracked = self._git(workspace, "ls-files", "--cached", "-z")
            untracked = self._git(workspace, "ls-files", "--others", "--exclude-standard", "-z")
            if tracked.returncode or untracked.returncode:
                return self._pending(claim, "commit", "publication paths could not be verified")
            from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES

            tracked_paths = sorted({path for path in tracked.stdout.split("\0") if path})
            untracked_paths = sorted({path for path in untracked.stdout.split("\0") if path and not any(part in DISPOSABLE_DIRECTORY_NAMES for part in Path(path).parts)})
            paths = sorted(set(tracked_paths) | set(untracked_paths))
            if not paths:
                return self._pending(claim, "commit", "publication paths are unavailable")
            status = self._git(workspace, "--literal-pathspecs", "status", "--porcelain", "--", *paths)
            if status.returncode:
                return self._pending(claim, "commit", status.stderr or "git status failed")
            if not status.stdout.strip() and head.stdout.strip() == record.source_commit:
                if record.cloud_hosted_check:
                    return IssuePublicationResult(job_id, "pending", diagnostic="Hosted verification requires a published candidate")
                if managed_contract is not None:
                    result = self._managed_no_change(record, authenticated=True)
                    assert result is not None
                    return result
                if not self._store.record_effect(claim, "commit", "skipped", "authenticated no-change result"):
                    return IssuePublicationResult(job_id, "pending", diagnostic="no-change commit checkpoint failed")
                if not self._store.record_effect(claim, "publication", "skipped", "no changes"):
                    return IssuePublicationResult(job_id, "pending", diagnostic="no-change publication checkpoint failed")
                if not self._store.settle(claim, "no_change"):
                    return IssuePublicationResult(job_id, "pending", diagnostic="could not settle no-change result")
                self._finish_execution(record)
                return IssuePublicationResult(job_id, "no_change", verification_id=self._completed_evidence(record, "product_verification"))
            if not status.stdout.strip() and head.stdout.strip() != record.source_commit:
                parent = self._git(workspace, "rev-parse", "HEAD^")
                if parent.returncode or parent.stdout.strip() != record.source_commit:
                    return self._pending(claim, "commit", "existing commit is not the exact controller commit", "indeterminate")
                commit_sha = head.stdout.strip()
                if not self._store.record_effect(claim, "commit", "completed", commit_sha):
                    return IssuePublicationResult(job_id, "pending", diagnostic="recovered commit checkpoint failed")
            else:
                # Updating tracked paths respects their existing authority even
                # when a later ignore rule excludes the containing directory.
                for mode, candidates in (("-u", tracked_paths), ("-A", untracked_paths)):
                    if not candidates:
                        continue
                    add = self._git(workspace, "--literal-pathspecs", "add", mode, "--", *candidates)
                    if add.returncode:
                        return self._pending(claim, "commit", add.stderr or "git add failed")
                committed = git_commit_with_retry(f"Auto-Coder: Address issue #{record.target_number}", cwd=str(workspace))
                if not committed.success:
                    return self._pending(claim, "commit", committed.stderr or "commit failed", "failed")
                head = self._git(workspace, "rev-parse", "HEAD")
                if head.returncode or not head.stdout.strip() or head.stdout.strip() == record.source_commit:
                    return self._pending(claim, "commit", "commit did not produce a new exact head", "failed")
                commit_sha = head.stdout.strip()
                if not self._store.record_effect(claim, "commit", "completed", commit_sha):
                    return IssuePublicationResult(job_id, "pending", diagnostic="commit checkpoint failed")

        recovered_pr = None
        try:
            if recovery_receipt is not None:
                if recovery_receipt.state not in {"pending", "completed"}:
                    raise ValueError("Recovery receipt state is unavailable")
                retained_request, retained_operator = retained_recovery(record, commit_sha, recovery_receipt.evidence)
                if recovery is not None and recovery != retained_request:
                    raise ValueError("Recovery conflicts with the durable exact authorization")
                recovery, operator = retained_request, retained_operator
            if recovery is not None:
                validate_publication_receipts(self._store, record, recovery.pr_number)
                recovered_pr, tree = validate_recovery(self._github, record, commit_sha, manifest, recovery)
                evidence = recovery_evidence(record, recovery, operator, tree)
                if recovery_receipt is not None and recovery_receipt.evidence != evidence:
                    raise ValueError("Recovery receipt contradicts current job authority")
                if recovery_receipt is None:
                    if not operator or self._github.issue_publication_operator_strict(record.repository) != operator:
                        raise ValueError("Recovery has no authenticated operator")
                    validate_publication_receipts(self._store, record, recovery.pr_number)
                    intent = self._store.claim_effect_intent_if_absent(claim, "operator_recovery", evidence)
                    if intent.effect.evidence != evidence:
                        raise ValueError("A conflicting recovery authorization already exists")
                    recovery_receipt = intent.effect
        except Exception as exc:
            return IssuePublicationResult(job_id, "pending", diagnostic=f"Manual publication recovery deferred: {exc}", pending_reason=PublicationPendingReason.RECOVERY_UNAVAILABLE)

        if recovered_pr is None:
            return self._publish_branch(claim, workspace, commit_sha, manifest, managed_contract, owner)
        return self._associate_pr(claim, manifest, managed_contract, owner, recovered_pr, recovery)

    def _reserve_publication(self, claim: LocalJobClaim) -> WorkflowBindingResult | IssuePublicationResult:
        record = claim.record
        # Reserve the role before the GitHub effect.  The job identity is the
        # immutable publication attempt, so replay and concurrent finalizers
        # converge on this same reservation rather than creating another PR.
        binding_store = self._binding_store(record.repository)
        specification_repository = record.specification_repository or self._specification_repository
        specification_branch = record.specification_branch or self._specification_branch
        if not specification_repository or not specification_branch:
            return self._pending(
                claim,
                "pr_binding",
                "resolved specification repository pair is required before PR publication",
                "indeterminate",
            )
        try:
            reservation = binding_store.reserve(
                target_branch=self._target_branch(record.source_ref),
                head_repository=record.repository,
                head_ref=record.work_branch,
                purpose=WorkflowPrPurpose.IMPLEMENTATION,
                members=(record.target_number,),
                publication_attempt=record.job_id,
                implementation_repository=record.repository,
                specification_repository=specification_repository,
                specification_branch=specification_branch,
            )
        except ValueError as exc:
            return self._pending(claim, "pr_binding", str(exc), "indeterminate")
        if reservation.disposition not in {WorkflowBindingDisposition.RESERVED, WorkflowBindingDisposition.CONFIRMED} or reservation.binding is None:
            return self._pending(claim, "pr_binding", reservation.diagnostic or "implementation PR role could not be reserved", "indeterminate")

        return reservation

    def _publish_branch(self, claim: LocalJobClaim, workspace: Path, commit_sha: str, manifest: Mapping[str, object], managed_contract: Optional[ManagedImplementationContract], owner: ImplementationOwner) -> IssuePublicationResult:
        record = claim.record
        job_id = record.job_id
        private_retry = bool(re.fullmatch(r"[0-9a-f]{32}", record.upstream_attempt) and not record.cloud_predecessor)
        reserved_binding = None
        if private_retry:
            if record.work_branch != f"issue-{record.target_number}-attempt-{record.upstream_attempt}" or record.work_branch == record.implementation_target_branch:
                return self._head_conflict(claim)
            reservation = self._reserve_publication(claim)
            if isinstance(reservation, IssuePublicationResult):
                return reservation
            reserved_binding = reservation.binding
        if record.explicit_destination:
            parents = self._git(workspace, "show", "-s", "--format=%P", commit_sha)
            if parents.returncode or parents.stdout.strip() != record.source_commit:
                return self._pending(claim, "publication_head", "Work head is not the direct child of the retained Issue source", "indeterminate")
        remote = self._git(workspace, "ls-remote", "--heads", "origin", f"refs/heads/{record.work_branch}")
        remote_sha = remote.stdout.split()[0] if remote.returncode == 0 and remote.stdout.strip() else ""
        if remote.returncode != 0:
            return self._pending(claim, "publication_head", remote.stderr or "remote branch lookup unavailable", "indeterminate")
        if private_retry and remote_sha:
            push = self._store.get_effect_strict(job_id, record.execution_incarnation, "push")
            if not push or push.evidence != commit_sha or push.state not in {"pending", "completed", "indeterminate"}:
                return self._head_conflict(claim)
        if remote_sha and remote_sha != commit_sha:
            return self._head_conflict(claim)
        if remote_sha != commit_sha:
            if record.explicit_destination or private_retry:
                # A PR can outlive its deleted work ref. Recreating it would
                # attach this job's changes to an unverified publication.
                try:
                    existing = self._lookup_pr(record.repository, record.work_branch)
                except Exception as exc:
                    return self._pending(claim, "publication_head", f"PR lookup unavailable before push: {exc}", "indeterminate")
                if existing is not None:
                    reason = self._base_diagnostic(existing, record) or "Existing PR owns the missing work branch"
                    return self._pending(claim, "publication_head", reason, "indeterminate")
            if self._followup_source_changed(record):
                return IssuePublicationResult(job_id, "pending", diagnostic="Cloud follow-up source changed or unavailable")
            IssueJobWorkspaceProducer.require_live_target(record)
            if private_retry:
                current = self._binding_store(record.repository).get_active(record.target_number, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=record.repository)
                if current.disposition != WorkflowBindingDisposition.RESERVED or current.binding != reserved_binding:
                    return self._pending(claim, "pr_binding", "Publication ownership changed before branch creation")
            if not self._store.record_effect(claim, "push", "pending", commit_sha):
                return IssuePublicationResult(job_id, "pending", diagnostic="Cannot checkpoint a new push for the missing work branch")
            # An all-zero lease requires the work ref to remain absent. Even an
            # ancestor appearing after ls-remote cannot be extended by this job.
            pushed = git_push(cwd=str(workspace), remote="origin", branch=record.work_branch, commit_message=f"Auto-Coder: Address issue #{record.target_number}", expected_remote_sha="0" * len(commit_sha) if record.explicit_destination or private_retry else None, recover_on_failure=False)
            if not pushed.success:
                observed = self._git(workspace, "ls-remote", "--heads", "origin", f"refs/heads/{record.work_branch}")
                if observed.returncode == 0 and observed.stdout.strip() and observed.stdout.split()[0] != commit_sha:
                    return self._head_conflict(claim)
                return self._pending(claim, "push", pushed.stderr or "push failed", "indeterminate")
            confirmed = self._git(workspace, "ls-remote", "--heads", "origin", f"refs/heads/{record.work_branch}")
            confirmed_sha = confirmed.stdout.split()[0] if confirmed.returncode == 0 and confirmed.stdout.strip() else ""
            if confirmed.returncode != 0 or confirmed_sha != commit_sha:
                return self._pending(claim, "push", "push could not be authoritatively confirmed", "indeterminate")
        if not self._store.record_effect(claim, "push", "completed", commit_sha):
            return IssuePublicationResult(job_id, "pending", diagnostic="push checkpoint failed")

        return self._associate_pr(claim, manifest, managed_contract, owner)

    def _head_conflict(self, claim: LocalJobClaim) -> IssuePublicationResult:
        diagnostic = "Remote work branch has a different exact head; explicit authenticated recovery is required"
        self._store.record_effect(claim, "publication_head", "indeterminate", diagnostic)
        return IssuePublicationResult(claim.record.job_id, "pending", diagnostic=diagnostic, pending_reason=PublicationPendingReason.REMOTE_HEAD_CONFLICT)

    def _require_retry_authority(self, record: LocalJobRecord, retry: _CreateRetry) -> None:
        from .issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard

        if record != retry.job or record.state is not LocalJobState.DOWNSTREAM_EFFECTS_PENDING or record.invocation_outcome is not InvocationOutcome.COMPLETED or not record.provider_entered or not record.workspace_path:
            raise ValueError("Retry requires the original completed Issue job pending publication")
        if not re.fullmatch(r"[0-9a-f]{40}", retry.head) or retry.head == record.source_commit or record.work_branch == record.implementation_target_branch:
            raise ValueError("Invalid pushed result or work branch")
        for name in ("commit", "push"):
            if self._completed_evidence(record, name) != retry.head:
                raise ValueError(f"Expected head differs from the completed {name} checkpoint")
        for name in ("pr", "pr_dispatch"):
            effect = self._store.get_effect_strict(record.job_id, record.execution_incarnation, name)
            if effect is None or effect.state not in {"pending", "indeterminate"}:
                raise ValueError("PR creation does not have an unresolved dispatch")
        for name in ("operator_recovery", "pr_precreate_candidate", "association", "opensandbox_session"):
            if self._store.get_effect_strict(record.job_id, record.execution_incarnation, name) is not None:
                raise ValueError(f"Retry conflicts with retained {name} evidence")
        organization, repository = record.repository.split("/")
        identity = IssueAttemptIdentity(organization, repository, record.target_number, record.upstream_attempt)
        admission = IssueDispatchGuard().inspect_local_job_authority(identity)
        if admission is None or admission.admitted or (admission.backend_name, admission.claim_incarnation) != (record.backend_name, record.upstream_incarnation) or admission.provider_reference not in {"", record.job_id}:
            raise ValueError("Original implementation dispatch is unavailable")
        owner = ImplementationOwner("issue", record.target_number)
        if not record.owner_incarnation or self._slots.owner_incarnation(owner) != record.owner_incarnation or self._slots.implementation_generation(owner) != record.owner_generation:
            raise ValueError("Original implementation owner changed")
        active = self._binding_store(record.repository).get_active(record.target_number, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=record.repository)
        if active.disposition is not WorkflowBindingDisposition.RESERVED or active.binding is None or active.binding.publication_attempt != record.job_id or active.binding.pr_number is not None:
            raise ValueError("Original implementation PR reservation is unavailable")

    def _record_retry_request(self, claim: LocalJobClaim, retry: _CreateRetry) -> None:
        # Archive the unresolved evidence even if a late PR is reconciled.
        # This records an operator request, never permission for a future send.
        record = claim.record
        dispatch = self._store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_dispatch")
        if not dispatch or dispatch.state not in {"pending", "indeterminate"}:
            raise ValueError("Original dispatch changed before retry")
        history = self._store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_create_retry")
        attempts = json.loads(history.evidence) if history else []
        attempts.append(dict(operator=retry.operator, head=retry.head, previous_state=dispatch.state, previous_evidence=dispatch.evidence))
        if not self._store.record_effect(claim, "pr_create_retry", "completed", json.dumps(attempts)):
            raise ValueError("Could not checkpoint the explicit retry")

    def _authorize_retry_send(self, claim: LocalJobClaim, retry: _CreateRetry, dispatch: LocalJobEffect) -> bool:
        record = claim.record
        candidate = self._retry_candidate(record, retry.head)
        if candidate is not None:
            # Preserve this positive observation even if the association read fails.
            if not self._store.record_effect(claim, "pr_dispatch", "completed", f"reconciled:{candidate['number']}"):
                raise ValueError("Reconciled provider dispatch could not be checkpointed")
            return False
        self._require_remote_head(record, retry.head)
        if self._store.get(record.job_id) != record or self._store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_dispatch") != dispatch:
            raise ValueError("Publication changed before retry")
        self._require_retry_authority(record, retry)
        if not self._store.record_effect(claim, "pr_dispatch", "pending", "publisher entered before provider disposition"):
            raise ValueError("Could not checkpoint the retry dispatch")
        return True

    def _require_remote_head(self, record: LocalJobRecord, head: str) -> None:
        ref = f"refs/heads/{record.work_branch}"
        remote = self._git(Path(record.workspace_path), "ls-remote", "--heads", "origin", ref)
        if remote.returncode or remote.stdout.splitlines() != [f"{head}\t{ref}"]:
            raise ValueError("Remote work branch is missing, changed or unverifiable")

    def _retry_candidate(self, record: LocalJobRecord, head: str) -> Optional[Mapping[str, object]]:
        repo = record.repository
        if self._github.get_branch_tip_sha_strict(repo, record.work_branch) != head:
            raise ValueError("GitHub work branch no longer matches the pushed result")
        rows = self._github.get_pull_requests_for_head_strict(repo, repo, record.work_branch)
        if len(rows) > 1:
            raise ValueError("Multiple PRs reference the work branch")
        numbers = set(self._github.get_pull_request_numbers_for_commit(repo, head))
        if rows:
            self._require_retry_candidate(rows[0], record, head)
            numbers.add(rows[0]["number"])
        if not numbers:
            return None
        if len(numbers) != 1:
            raise ValueError("Conflicting PRs reference the work branch or commit")
        number = numbers.pop()
        pr = self._github.get_pull_request_metadata_strict(repo, number)
        self._require_retry_candidate(pr, record, head)
        if pr["number"] != number or pr.get("merged") is not False:
            raise ValueError("Open PR identity is unavailable")
        validate_publication_receipts(self._store, record, number)
        return pr

    def _require_retry_candidate(self, pr: Mapping[str, object], record: LocalJobRecord, head: str) -> None:
        from .issue_context import merge_closing_issue_references

        native_head = pr.get("head")
        closing = merge_closing_issue_references(str(pr.get("body") or ""), record.repository)
        closing.update(merge_closing_issue_references(str(pr.get("title") or ""), record.repository))
        if (
            closing != {(record.repository.casefold(), record.target_number)}
            or not is_attributable_pr_number(self._attributable_pr(pr, record))
            or self._observed_pr_identity(pr) != (record.repository, record.implementation_target_branch, record.repository, record.work_branch)
            or not isinstance(native_head, Mapping)
            or native_head.get("sha") != head
            or pr.get("state") != "open"
            or pr.get("merged")
            or pr.get("merged_at")
            or publication_attempt_marker(record.job_id) not in str(pr.get("body") or "")
        ):
            raise ValueError("PR does not match the original open publication and exact pushed head")

    def _associate_pr(
        self, claim: LocalJobClaim, manifest: Mapping[str, object], managed_contract: Optional[ManagedImplementationContract], owner: ImplementationOwner, recovered_pr: Optional[Mapping[str, object]] = None, recovery: Optional[IssuePublicationRecovery] = None, retry: Optional[_CreateRetry] = None
    ) -> IssuePublicationResult:
        from .managed_implementation_handoff import retain_product_role

        record = claim.record
        job_id = record.job_id

        binding_store = self._binding_store(record.repository)
        reservation = self._reserve_publication(claim)
        if isinstance(reservation, IssuePublicationResult):
            return reservation
        assert reservation.binding is not None

        history = self._store.get_effect_strict(job_id, record.execution_incarnation, "pr_create_retry")
        exact_head = ""
        if recovery is None and (retry or history):
            exact_head = self._completed_evidence(record, "commit")
            if not history or not exact_head or json.loads(history.evidence)[-1]["head"] != exact_head:
                raise ValueError("Retry history requires the original exact publication")

        def lookup():
            if exact_head:
                from .util.gh_cache import authenticated_publication

                with authenticated_publication():
                    return self._retry_candidate(record, exact_head)
            return self._lookup_pr(record.repository, record.work_branch)

        try:
            existing = recovered_pr if recovery is not None else lookup()
        except Exception as exc:
            return self._pending(claim, "pr_lookup", f"PR lookup unavailable: {exc}", "indeterminate")
        base_diagnostic = self._base_diagnostic(existing, record)
        if base_diagnostic:
            return self._pending(claim, "pr", base_diagnostic, "indeterminate")
        pr_number = recovery.pr_number if recovery is not None else self._attributable_pr(existing, record)
        if existing is not None and pr_number is None:
            return self._pending(claim, "pr", "branch is associated with an unrelated or contradictory PR", "indeterminate")
        prior_pr_effect = self._store.get_effect_strict(record.job_id, record.execution_incarnation, "pr")
        dispatch_effect = self._store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_dispatch")
        precreate_candidate = self._store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_precreate_candidate")
        confirmed_replay = reservation.disposition is WorkflowBindingDisposition.CONFIRMED and reservation.binding.pr_number == pr_number
        attributable_dispatch = dispatch_effect is not None and dispatch_effect.state == "completed"
        attributable_unknown_dispatch = dispatch_effect is not None and dispatch_effect.state in {"pending", "indeterminate"} and existing is not None and publication_attempt_marker(record.job_id) in str(existing.get("body") or "")
        if recovery is None and pr_number is not None and not attributable_dispatch and not attributable_unknown_dispatch and not confirmed_replay:
            return self._pending(
                claim,
                "pr_candidate",
                f"PR #{pr_number} predates durable publication-attempt evidence and cannot be claimed",
                "indeterminate",
            )
        if recovery is None and pr_number is not None and prior_pr_effect is not None and prior_pr_effect.state in {"failed", "blocked"} and not confirmed_replay:
            return self._pending(
                claim,
                "pr_candidate",
                f"PR #{pr_number} cannot be attributed to an unsent publication attempt",
                "indeterminate",
            )
        if recovery is None and pr_number is not None and precreate_candidate is not None and not confirmed_replay:
            return self._pending(
                claim,
                "pr_candidate",
                f"PR #{pr_number} was observed before this attempt sent a create request",
                "indeterminate",
            )
        if recovery is None and pr_number is not None and attributable_unknown_dispatch and not confirmed_replay:
            validate_publication_receipts(self._store, record, pr_number)
            if not self._store.record_effect(claim, "pr_dispatch", "completed", f"reconciled:{pr_number}"):
                return IssuePublicationResult(job_id, "pending", diagnostic="reconciled provider dispatch could not be checkpointed")
            dispatch_effect = self._store.get_effect(record.job_id, record.execution_incarnation, "pr_dispatch")
        if pr_number is None:
            if retry is None and (history is not None or (dispatch_effect is not None and dispatch_effect.state != "failed") or (prior_pr_effect is not None and prior_pr_effect.state != "failed")):
                return IssuePublicationResult(job_id, "pending", diagnostic="prior PR creation requires authoritative reconciliation")
            IssueJobWorkspaceProducer.require_live_target(record)
            if self._followup_source_changed(record):
                return IssuePublicationResult(job_id, "pending", diagnostic="Cloud follow-up source changed or unavailable")
            if retry is None:
                if not self._store.record_effect(claim, "pr", "pending", "create requested"):
                    return IssuePublicationResult(job_id, "pending", diagnostic="PR creation checkpoint failed before publisher entry")
                if not self._store.record_effect(claim, "pr_dispatch", "pending", "publisher entered before provider disposition"):
                    # The publisher has not been entered, so this is authoritatively
                    # unsent. Make the earlier intent checkpoint retryable when the
                    # store is available; if this write also fails, its pending state
                    # remains a safe reconciliation fence.
                    self._store.record_effect(claim, "pr", "failed", "provider dispatch checkpoint failed before publisher entry")
                    return IssuePublicationResult(job_id, "pending", diagnostic="provider dispatch checkpoint failed before publisher entry")

            retry_entered = False
            try:
                summary = str(manifest.get("output", ""))
                if retry is not None:
                    original_dispatch = dispatch_effect

                    def guard() -> bool:
                        nonlocal retry_entered
                        if retry_entered or original_dispatch is None:
                            raise PrCreationDefinitelyUnsent("No unresolved retry dispatch")
                        retry_entered = self._authorize_retry_send(claim, retry, original_dispatch)
                        return retry_entered

                    create_result = self._create_pr(record, summary, retry_guard=guard)
                else:
                    create_result = self._create_pr(record, summary)
                if isinstance(create_result, PrCreationEvidence):
                    if create_result.disposition == "preexisting" and retry is None:
                        self._store.record_effect(
                            claim,
                            "pr_precreate_candidate",
                            "completed",
                            create_result.diagnostic,
                        )
                        self._store.record_effect(claim, "pr_dispatch", "failed", "publisher observed a candidate before send")
                        self._store.record_effect(claim, "pr", "indeterminate", create_result.diagnostic)
                        return IssuePublicationResult(job_id, "pending", diagnostic=create_result.diagnostic)
                    if create_result.disposition == "definitely_unsent":
                        raise PrCreationDefinitelyUnsent(create_result.diagnostic)
                    if create_result.disposition == "accepted":
                        if not is_attributable_pr_number(create_result.pr_number):
                            self._store.record_effect(claim, "pr_dispatch", "indeterminate", create_result.dispatch_diagnostic or "provider acceptance omitted an attributable PR number")
                            return IssuePublicationResult(job_id, "pending", diagnostic="provider acceptance omitted an attributable PR number")
                        if not self._store.record_effect(claim, "pr_dispatch", "completed", f"accepted:{create_result.pr_number}"):
                            return IssuePublicationResult(job_id, "pending", diagnostic="Accepted PR dispatch could not be checkpointed")
                        self._store.record_effect(
                            claim,
                            "pr",
                            "pending",
                            f"provider accepted create for PR #{create_result.pr_number}",
                        )
                    elif create_result.disposition == "unknown":
                        self._store.record_effect(claim, "pr_dispatch", "indeterminate", create_result.dispatch_diagnostic or create_result.diagnostic or "provider send outcome is unknown")
                else:
                    # Lightweight adapters that return normally have crossed
                    # their create boundary. Production adapters return the
                    # structured provider disposition above.
                    self._store.record_effect(claim, "pr_dispatch", "completed", "publisher returned after create boundary")
                if isinstance(create_result, str) and create_result.startswith("Validation failed for issue PR:"):
                    raise PrCreationDefinitelyUnsent(create_result)
            except PrCreationDefinitelyUnsent as exc:
                if retry is not None:
                    # This send was refused. The earlier one is still unknown.
                    return IssuePublicationResult(job_id, "pending", diagnostic=f"PR retry was not sent: {exc}")
                self._store.record_effect(claim, "pr_dispatch", "failed", str(exc))
                self._store.record_effect(claim, "pr", "failed", str(exc))
                return IssuePublicationResult(job_id, "pending", diagnostic=f"PR creation was definitely unsent: {exc}")
            except Exception as exc:
                if retry is not None and not retry_entered:
                    return IssuePublicationResult(job_id, "pending", diagnostic=f"PR retry preparation failed: {type(exc).__name__}")
                self._store.record_effect(claim, "pr_dispatch", "indeterminate", f"publisher outcome unknown: {type(exc).__name__}")
            try:
                existing = lookup()
            except Exception as exc:
                return self._pending(claim, "pr", f"PR create result is unknown and reconciliation failed: {exc}", "indeterminate")
            base_diagnostic = self._base_diagnostic(existing, record)
            if base_diagnostic:
                return self._pending(claim, "pr", base_diagnostic, "indeterminate")
            pr_number = self._attributable_pr(existing, record)
            if pr_number is None:
                return self._pending(claim, "pr", "PR creation is not authoritatively confirmed", "indeterminate")
            dispatch_effect = self._store.get_effect(record.job_id, record.execution_incarnation, "pr_dispatch")
            if dispatch_effect is not None and dispatch_effect.state in {"pending", "indeterminate"} and existing is not None and publication_attempt_marker(record.job_id) in str(existing.get("body") or ""):
                if not self._store.record_effect(claim, "pr_dispatch", "completed", f"reconciled:{pr_number}"):
                    return IssuePublicationResult(job_id, "pending", diagnostic="reconciled provider dispatch could not be checkpointed")
                dispatch_effect = self._store.get_effect(record.job_id, record.execution_incarnation, "pr_dispatch")
            if dispatch_effect is None or dispatch_effect.state != "completed":
                return self._pending(claim, "pr_candidate", f"PR #{pr_number} has no attributable provider dispatch evidence", "indeterminate")
        if dispatch_effect is not None and dispatch_effect.state == "completed" and dispatch_effect.evidence.startswith(("accepted:", "reconciled:")) and dispatch_effect.evidence.split(":", 1)[1] != str(pr_number):
            return self._pending(claim, "pr_candidate", f"PR #{pr_number} contradicts the accepted provider receipt", "indeterminate")
        observed_identity = self._observed_pr_identity(existing)
        if observed_identity is None:
            return self._pending(claim, "pr_binding", f"PR #{pr_number} identity is incomplete", "indeterminate")
        if recovery is not None:
            try:
                from .managed_implementation_handoff import current_job_contract

                current_job_contract(self._github, record)
                validate_publication_receipts(self._store, record, recovery.pr_number)
                if self._slots.owner_incarnation(owner) != record.owner_incarnation or self._slots.implementation_generation(owner) != record.owner_generation:
                    raise ValueError("Recovery implementation owner changed")
                validate_recovery(self._github, record, self._completed_evidence(record, "commit"), manifest, recovery)
                validate_publication_receipts(self._store, record, recovery.pr_number)
            except Exception as exc:
                return IssuePublicationResult(job_id, "pending", diagnostic=f"Recovery changed before association: {exc}", pending_reason=PublicationPendingReason.RECOVERY_UNAVAILABLE)
        try:
            require_pr_destination(self._github, record.repository, record.target_number, pr_number, record.implementation_target_branch, head_ref=record.work_branch, head_repository=record.repository, role=reservation.binding)
        except ValueError as exc:
            return self._pending(claim, "pr_binding", str(exc), "indeterminate")
        if exact_head:
            from .managed_implementation_handoff import current_job_contract

            current_job_contract(self._github, record)
            live = lookup()
            if live is None or live["number"] != pr_number:
                raise ValueError("PR changed before association")
            self._require_remote_head(record, exact_head)
            if self._slots.owner_incarnation(owner) != record.owner_incarnation or self._slots.implementation_generation(owner) != record.owner_generation:
                raise ValueError("Implementation owner changed before association")
        confirmed_binding = binding_store.confirm(
            reservation.binding.binding_id,
            pr_number,
            repository=observed_identity[0],
            target_branch=observed_identity[1],
            head_repository=observed_identity[2],
            implementation_adoption=record.adopted_specification_id,
            head_ref=observed_identity[3],
        )
        if confirmed_binding.disposition is not WorkflowBindingDisposition.CONFIRMED:
            return self._pending(claim, "pr_binding", confirmed_binding.diagnostic or f"PR #{pr_number} role could not be confirmed", "indeterminate")
        if managed_contract is not None:
            try:
                retain_product_role(confirmed_binding)
            except Exception as exc:
                return self._pending(claim, "pr_binding", f"Retaining the product PR's managed role failed: {exc}")
        if not self._slots.record_implementation_pr_if_current(owner, pr_number, record.owner_incarnation, record.owner_generation):
            return self._pending(claim, "association", f"ownership association for PR #{pr_number} failed")
        if _opensandbox_durable_result(manifest, record.backend_name):
            try:
                handoff = retained_issue_handoff(record)
                if handoff is None or handoff.provider != OPENSANDBOX_PROVIDER:
                    raise ValueError("OpenSandbox session binding awaits its admitted provider")
                require_job_route(record)
                commit = self._completed_evidence(record, "commit")
                publication = SessionPublication.parse(dict(repository=record.repository, issue=record.target_number, job=job_id, incarnation=record.execution_incarnation, source=record.source_commit, pr=pr_number, ref=record.work_branch, head=commit))
                if self._completed_evidence(record, "push") != commit or recovery is not None:
                    raise ValueError("OpenSandbox requires normal exact-head publication")
                live = self._github.get_pull_request_metadata_strict(record.repository, pr_number)
                head = live["head"]
                if live["number"] != pr_number or live["state"] != "open" or live.get("merged") or live.get("merged_at") or (head["repo"]["full_name"], head["ref"], head["sha"]) != (record.repository, record.work_branch, commit):
                    raise ValueError("OpenSandbox published PR head could not be verified")
                OpenSandboxBroker.configured().bind_session(publication)
                if not self._store.record_effect(claim, "opensandbox_session", "completed", f"{pr_number}:{commit}"):
                    raise ValueError("OpenSandbox binding checkpoint failed")
            except Exception:
                return self._pending(claim, "opensandbox_session", "OpenSandbox session binding could not be confirmed")
        if recovery is not None:
            receipt = self._store.get_effect_strict(job_id, record.execution_incarnation, "operator_recovery")
            if receipt is None or not self._store.record_effect(claim, "operator_recovery", "completed", receipt.evidence):
                return IssuePublicationResult(job_id, "pending", diagnostic="Recovery completion checkpoint failed")
        if not self._store.record_effect(claim, "pr", "completed", str(pr_number)) or not self._store.record_effect(claim, "association", "completed", str(pr_number)) or not self._store.settle(claim, f"pr:{pr_number}"):
            return IssuePublicationResult(job_id, "pending", pr_number, "final association checkpoint failed")
        self._finish_execution(record)
        return IssuePublicationResult(job_id, "published", pr_number)

    def _finish_execution(self, record: LocalJobRecord) -> None:
        """Release only the exact execution transferred by the Issue worker."""
        if not record.implementation_execution_id:
            return
        owner = ImplementationOwner("issue", record.target_number)
        if not record.owner_incarnation and not record.provider_entered:
            # Preparation may fail before the workspace captures the owner.
            # The transferred execution ID still identifies exactly what ended;
            # finish_execution cannot remove a replacement execution with another ID.
            self._slots.finish_execution(owner, record.implementation_execution_id)
            return
        if self._slots.owner_incarnation(owner) == record.owner_incarnation and self._slots.implementation_generation(owner) == record.owner_generation:
            self._slots.finish_execution(owner, record.implementation_execution_id)

    def _completed_evidence(self, record: LocalJobRecord, name: str) -> str:
        effect = self._store.get_effect(record.job_id, record.execution_incarnation, name)
        return effect.evidence if effect is not None and effect.state == "completed" else ""

    def _pending(self, claim: LocalJobClaim, name: str, diagnostic: str, state: str = "pending") -> IssuePublicationResult:
        self._store.record_effect(claim, name, state, diagnostic)
        return IssuePublicationResult(claim.record.job_id, "pending", diagnostic=diagnostic)

    @staticmethod
    def _attributable_pr(pr: Optional[Mapping[str, object]], record: LocalJobRecord) -> Optional[int]:
        if pr is None:
            return None
        number = pr.get("number")
        head = pr.get("head")
        head_ref = head.get("ref") if isinstance(head, Mapping) else pr.get("head_ref")
        base = pr.get("base")
        base_ref = base.get("ref") if isinstance(base, Mapping) else pr.get("base_ref")
        body = str(pr.get("body") or "")
        closes_target = re.search(rf"(?:^|\W)Closes\s+#{record.target_number}(?!\d)", body) is not None
        if isinstance(number, int) and head_ref == record.work_branch and base_ref == record.implementation_target_branch and closes_target:
            return number
        return None

    @staticmethod
    def _observed_pr_identity(pr: Optional[Mapping[str, object]]) -> Optional[tuple[str, str, str, str]]:
        if pr is None:
            return None
        base, head = pr.get("base"), pr.get("head")
        if not isinstance(base, Mapping) or not isinstance(head, Mapping):
            return None
        base_repo, head_repo = base.get("repo"), head.get("repo")
        if not isinstance(base_repo, Mapping) or not isinstance(head_repo, Mapping):
            return None
        values = (base_repo.get("full_name"), base.get("ref"), head_repo.get("full_name"), head.get("ref"))
        return tuple(values) if all(isinstance(value, str) and value for value in values) else None  # type: ignore[return-value]

    @staticmethod
    def _target_branch(source_ref: str) -> str:
        prefix = "refs/remotes/origin/"
        return source_ref[len(prefix) :] if source_ref.startswith(prefix) else source_ref

    @staticmethod
    def _base_diagnostic(pr: Optional[Mapping[str, object]], record: LocalJobRecord) -> str:
        if pr is None:
            return ""
        base = pr.get("base")
        base_ref = base.get("ref") if isinstance(base, Mapping) else pr.get("base_ref")
        if not isinstance(base_ref, str) or not base_ref:
            return "PR base branch is unavailable; recorded implementation target cannot be verified"
        if base_ref != record.implementation_target_branch:
            return f"PR base branch {base_ref!r} conflicts with recorded implementation target {record.implementation_target_branch!r}"
        return ""
