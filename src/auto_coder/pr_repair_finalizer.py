"""Publish one verified local PR repair artifact without invoking an editor."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from loguru import logger

from .checkout_lock import checkout_lock
from .controller_git_identity import ControllerGitIdentity, ControllerGitIdentityError, load_pr_repair_git_identity, resolve_controller_git_identity
from .git_branch import git_commit_with_retry
from .git_commit import git_push
from .local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobRecord, LocalJobState, LocalJobStore
from .opensandbox_issue import OPENSANDBOX_PROVIDER, record_session_repair_publication
from .operator_followup import pr_resubmission_input
from .pr_automation_guard import PRGuardDecision, assess_local_pr_automation
from .pr_repair_workspace import PRRepairResultManifest, PRRepairWorkspaceError, PRRepairWorkspaceProducer
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .workspace_ownership import verify_ownership


class PRRepairPublicationDisposition(str, Enum):
    PUBLISHED = "published"
    PENDING = "pending"
    STALE = "stale"
    REFUSED = "refused"
    NO_CHANGE = "no_change"
    CANNOT_FIX = "cannot_fix"


@dataclass(frozen=True)
class PRRepairTargetObservation:
    repository: str
    pr_number: int
    head_repository: str
    head_ref: str
    head_sha: str
    base_repository: str
    base_ref: str
    base_sha: str
    open: bool
    merged: bool
    owner_allowed: bool


@dataclass(frozen=True)
class PRRepairPublicationResult:
    job_id: str
    disposition: PRRepairPublicationDisposition
    candidate_sha: str = ""
    diagnostic: str = ""
    retry_error: Exception | None = None
    indeterminate_commit: bool = False


TargetObserver = Callable[[str, int], PRRepairTargetObservation]
InvalidationWake = Callable[[str, int, str], bool]
ExecutionCompletion = Callable[[LocalJobRecord], None]


class PRRepairJobFinalizer:
    """Controller boundary between retained repair output and a PR branch."""

    def __init__(
        self,
        store: LocalJobStore,
        observe_target: TargetObserver,
        wake: InvalidationWake,
        *,
        observe_conflict_target: TargetObserver | None = None,
        finish_execution: ExecutionCompletion | None = None,
        new_effect_authorizer: Callable[[str, int], PRGuardDecision] | None = None,
        session_target: Callable[[LocalJobRecord, PRRepairResultManifest, str], PRRepairTargetObservation] | None = None,
    ) -> None:
        self._store = store
        self._observe_target = observe_target
        self._session_target = session_target
        self._observe_conflict_target = observe_conflict_target or observe_target
        self._wake = wake
        self._finish_execution = finish_execution
        self._new_effect_authorizer = new_effect_authorizer
        self._workspace = PRRepairWorkspaceProducer(store)

    def _observe(self, record: LocalJobRecord) -> PRRepairTargetObservation:
        observer = self._observe_conflict_target if record.kind is LocalJobKind.PR_MERGE_CONFLICT else self._observe_target
        return observer(record.repository, record.target_number)

    def _publication_target(self, record: LocalJobRecord, manifest: PRRepairResultManifest, candidate: str) -> PRRepairTargetObservation:
        if pr_resubmission_input(record) is not None:
            if self._session_target is None or record.source_commit != manifest.head_sha:
                raise PRRepairWorkspaceError("Missing resubmitted PR repair publication authority")
            return self._session_target(record, manifest, candidate or manifest.head_sha)
        if record.backend_name != OPENSANDBOX_PROVIDER:
            return self._observe(record)
        if self._session_target is None or record.source_commit != manifest.head_sha:
            raise PRRepairWorkspaceError("Missing OpenSandbox publication authority")
        push = self._store.get_effect_strict(record.job_id, record.execution_incarnation, "push")
        if push is None:
            return self._session_target(record, manifest, manifest.head_sha)
        # Only the already verified candidate with its own durable send intent
        # may be observed through the development revision fence.
        from .development_pr_admission import development_repair_observation

        evidence = self._decode(push.evidence)
        if not candidate or (evidence.get("candidate_sha"), evidence.get("artifact_id"), evidence.get("head_ref")) != (candidate, record.result_reference, manifest.head_ref) or (push.state != "completed" and evidence.get("expected_head") != manifest.head_sha):
            raise PRRepairWorkspaceError("OpenSandbox push evidence changed")
        with development_repair_observation(record, manifest.head_ref, candidate, controller_verified_merge=manifest.completion_source == "controller_verified_merge"):
            return self._session_target(record, manifest, candidate)

    def _finalize_current_conflict_head(self, record: LocalJobRecord) -> PRRepairPublicationResult:
        authority = self._store.get_pr_repair_claim(record.job_id)
        artifact = self._store.get_execution_result_artifact(record.job_id, record.execution_incarnation)
        if authority is None or artifact is None or artifact.artifact_id != record.result_reference or artifact.outcome is not InvocationOutcome.NO_CHANGE or artifact.output != authority.base_identity or record.provider_entered:
            return self._result(record.job_id, PRRepairPublicationDisposition.REFUSED, diagnostic="exact no-change evidence is unavailable")
        if record.state is LocalJobState.SETTLED:
            disposition = PRRepairPublicationDisposition.NO_CHANGE if record.diagnostic == InvocationOutcome.NO_CHANGE.value else PRRepairPublicationDisposition.STALE
            return self._finish_terminal(record, disposition, record.diagnostic)
        expected = PRRepairTargetObservation(
            record.repository,
            record.target_number,
            authority.head_repository,
            authority.head_ref,
            authority.head_sha,
            authority.base_repository,
            authority.base_ref,
            authority.base_identity,
            True,
            False,
            True,
        )
        if self._observe(record) != expected:
            return self._finish_terminal(record, PRRepairPublicationDisposition.STALE, "PR target changed after the no-conflict observation")
        return self._finish_terminal(record, PRRepairPublicationDisposition.NO_CHANGE, InvocationOutcome.NO_CHANGE.value)

    @staticmethod
    def _git(cwd: Path, *args: str, check: bool = True) -> str:
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        if check and result.returncode:
            raise PRRepairWorkspaceError(f"Git {args[0]} failed during repair publication")
        return result.stdout.strip() if result.returncode == 0 else ""

    @staticmethod
    def _evidence(**values: object) -> str:
        return json.dumps({"schema_version": 1, **values}, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _decode(evidence: str) -> dict[str, object]:
        value = json.loads(evidence)
        if not isinstance(value, dict) or value.get("schema_version") != 1:
            raise ValueError("unsupported publication evidence")
        return value

    @staticmethod
    def _matches_target(observed: PRRepairTargetObservation, manifest: PRRepairResultManifest, *, candidate: str = "") -> bool:
        allowed_heads = {manifest.head_sha}
        if candidate:
            allowed_heads.add(candidate)
        return (
            observed.repository == manifest.repository
            and observed.pr_number == manifest.pr_number
            and observed.head_repository == manifest.head_repository == manifest.repository
            and observed.head_ref == manifest.head_ref
            and observed.head_sha in allowed_heads
            and observed.base_repository == manifest.base_repository
            and observed.base_ref == manifest.base_ref
            and observed.base_sha == manifest.base_sha
            and observed.open
            and not observed.merged
            and observed.owner_allowed
        )

    def _result(self, job_id: str, disposition: PRRepairPublicationDisposition, candidate: str = "", diagnostic: str = "", error: Exception | None = None) -> PRRepairPublicationResult:
        return PRRepairPublicationResult(job_id, disposition, candidate, diagnostic, error)

    def finalize(self, job_id: str) -> PRRepairPublicationResult:
        record = self._store.get(job_id)
        if record is None:
            return self._result(job_id, PRRepairPublicationDisposition.REFUSED, diagnostic="job is unavailable")
        if record.kind not in {LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_MERGE_CONFLICT}:
            return self._result(job_id, PRRepairPublicationDisposition.REFUSED, diagnostic="job is not a PR repair")
        lock = lock_path(record.repository, self._store.path, "pr-repair-publication", str(record.target_number))
        from .local_job_workspace_cleanup import authenticated_successful_disposition, workspace_reclamation_lock

        release_lock = workspace_reclamation_lock(self._store, record)
        ensure_lock_directory(lock)
        ensure_lock_directory(release_lock)
        try:
            with file_lock(release_lock), file_lock(lock, reentrant=False):
                current = self._store.get(job_id)
                if current is None or current.kind not in {LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_MERGE_CONFLICT} or current.execution_incarnation != record.execution_incarnation:
                    return self._result(job_id, PRRepairPublicationDisposition.REFUSED, diagnostic="job authority changed before finalization")
                record = current
                if record.invocation_outcome is InvocationOutcome.SUPERSEDED and record.kind is LocalJobKind.PR_MERGE_CONFLICT and not record.provider_entered:
                    artifact = self._store.get_execution_result_artifact(job_id, record.execution_incarnation)
                    if artifact is None or artifact.artifact_id != record.result_reference or not self._store.valid_conflict_supersession(record, artifact):
                        return self._result(job_id, PRRepairPublicationDisposition.REFUSED, diagnostic="exact conflict supersession evidence is unavailable")
                    return self._finish_terminal(record, PRRepairPublicationDisposition.STALE, "Conflict repair base branch tip changed before provider entry")
                if record.invocation_outcome is InvocationOutcome.NO_CHANGE:
                    if record.kind is LocalJobKind.PR_CI_FAILURE:
                        return self._finish_terminal(record, PRRepairPublicationDisposition.NO_CHANGE, "CI correction reported no change")
                    return self._finalize_current_conflict_head(record)
                # A settled replay is deliberately receipt-only: cleanup may
                # already have removed every Git object in the workspace.
                if record.state is LocalJobState.SETTLED:
                    if record.invocation_outcome is InvocationOutcome.CANNOT_FIX:
                        return self._finish_terminal(record, PRRepairPublicationDisposition.CANNOT_FIX, "local PR repair cannot fix the selected failure")
                    if record.invocation_outcome in {InvocationOutcome.FAILED, InvocationOutcome.INTERRUPTED}:
                        return self._finish_terminal(
                            record,
                            PRRepairPublicationDisposition.REFUSED,
                            f"local PR repair ended with retained {record.invocation_outcome.value} evidence",
                        )
                    evidence = authenticated_successful_disposition(self._store, record)
                    if evidence is None or not evidence[1].startswith("published:"):
                        return self._result(job_id, PRRepairPublicationDisposition.REFUSED, diagnostic="settled job lacks complete publication receipts")
                    candidate = evidence[1].split(":", 1)[1]
                    self._retire_execution(record)
                    return self._result(job_id, PRRepairPublicationDisposition.PUBLISHED, candidate)
                with checkout_lock(record.workspace_path):
                    return self._finalize_locked(job_id)
        except ControllerGitIdentityError as exc:
            diagnostic = f"Repair publication deferred before commit intent. Check Controller App authority and repository Git identity, then retry finalization. {exc}"
            logger.warning("Job {}: {}", job_id, diagnostic)
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, diagnostic=diagnostic)
        except Exception as exc:
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, diagnostic=str(exc), error=exc)

    def _finalize_locked(self, job_id: str) -> PRRepairPublicationResult:
        record = self._store.get(job_id)
        if record is None or record.state not in {LocalJobState.RESULT_RECORDED, LocalJobState.DOWNSTREAM_EFFECTS_PENDING, LocalJobState.SETTLED}:
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, diagnostic="job has no completed result")
        claim = LocalJobClaim(record, True)
        if record.invocation_outcome is InvocationOutcome.CANNOT_FIX:
            return self._finish_terminal(record, PRRepairPublicationDisposition.CANNOT_FIX, "local PR repair cannot fix the selected failure")
        if record.invocation_outcome in {InvocationOutcome.FAILED, InvocationOutcome.INTERRUPTED}:
            return self._finish_terminal(
                record,
                PRRepairPublicationDisposition.REFUSED,
                f"local PR repair ended with retained {record.invocation_outcome.value} evidence",
            )
        if record.invocation_outcome is not InvocationOutcome.COMPLETED:
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, diagnostic="result outcome is unavailable")
        artifact = self._store.get_execution_result_artifact(job_id, record.execution_incarnation)
        if artifact is None or artifact.artifact_id != record.result_reference:
            return self._result(job_id, PRRepairPublicationDisposition.REFUSED, diagnostic="exact result artifact is unavailable")
        commit_effect = self._store.get_effect_strict(job_id, record.execution_incarnation, "commit")
        prepared_environment = None
        candidate = ""
        if commit_effect is not None and commit_effect.state == "completed":
            candidate = str(self._decode(commit_effect.evidence).get("candidate_sha") or "")
        try:
            recovery_candidate = candidate
            if commit_effect is not None and commit_effect.state == "pending":
                evidence = self._decode(commit_effect.evidence)
                if evidence.get("phase") != "prepared" and evidence.get("artifact_id") == artifact.artifact_id and record.workspace_path:
                    recovery_candidate = self._git(Path(record.workspace_path), "rev-parse", "HEAD")
            verified = self._workspace.revalidate_result(record, artifact, candidate_sha=recovery_candidate)
            manifest = verified.manifest
            workspace = Path(manifest.workspace)
            if self._git(workspace, "remote", "get-url", "--push", "origin") != manifest.remote:
                return self._result(job_id, PRRepairPublicationDisposition.REFUSED, candidate, "publication remote changed after artifact capture")
            if commit_effect is not None and commit_effect.state == "pending" and (not recovery_candidate or recovery_candidate == manifest.head_sha):
                # A target read cannot prove whether a commit child ran. Only
                # an intact, unconsumed CI preparation can still dispatch.
                if record.kind is not LocalJobKind.PR_CI_FAILURE or evidence.get("phase") != "prepared":
                    raise PRRepairWorkspaceError("commit intent is ambiguous and cannot be replayed")
                if any(self._store.get_effect_strict(job_id, record.execution_incarnation, name) is not None for name in ("push", "ci_wake")):
                    raise PRRepairWorkspaceError("CI commit preparation has downstream effects")
                binding = evidence.get("binding")
                if evidence.get("artifact_id") != verified.artifact_id or evidence.get("expected_parents") != [manifest.head_sha] or not isinstance(binding, str) or len(binding) != 64:
                    raise PRRepairWorkspaceError("CI commit preparation is incomplete")
                if not manifest.changed_files or any(char not in "0123456789abcdef" for char in binding):
                    raise PRRepairWorkspaceError("invalid CI commit preparation")
                self._check_commit_files(workspace, [name for name, _ in manifest.changed_files])
                self._ci_workspace_binding(record, manifest)
                tree = self._git(workspace, "write-tree")
                expected = self._evidence(phase="prepared", artifact_id=verified.artifact_id, expected_parents=[manifest.head_sha], tree=tree, binding=binding)
                if commit_effect.evidence != expected or not self._workspace.matches_result_tree(workspace, tree, manifest):
                    raise PRRepairWorkspaceError("CI commit preparation no longer matches")
                # Attribution can require a remote account lookup. Resolve it
                # once after local checks and before PR metadata or history.
                prepared_environment = self.commit_environment(record.repository, workspace)
                if self._ci_preparation(record, manifest, prepared_environment[1], tree) != commit_effect.evidence:
                    raise PRRepairWorkspaceError("CI commit preparation no longer matches")
        except Exception as exc:
            if commit_effect is None or commit_effect.state != "pending":
                raise
            return PRRepairPublicationResult(job_id, PRRepairPublicationDisposition.PENDING, diagnostic=str(exc), retry_error=exc, indeterminate_commit=True)

        if not candidate and recovery_candidate and recovery_candidate != manifest.head_sha:
            expected_parents = [manifest.head_sha]
            if record.kind is LocalJobKind.PR_MERGE_CONFLICT:
                expected_parents.append(manifest.base_sha)
            if not self._store.record_effect(
                claim,
                "commit",
                "completed",
                self._evidence(candidate_sha=recovery_candidate, artifact_id=verified.artifact_id, expected_parents=expected_parents),
            ):
                return self._result(job_id, PRRepairPublicationDisposition.PENDING, recovery_candidate, "recovered candidate checkpoint was not retained")
            candidate = recovery_candidate

        if record.state is LocalJobState.SETTLED:
            push_receipt = self._store.get_effect_strict(job_id, record.execution_incarnation, "push")
            wake_receipt = self._store.get_effect_strict(job_id, record.execution_incarnation, "ci_wake")
            if candidate and push_receipt is not None and push_receipt.state == "completed" and wake_receipt is not None and wake_receipt.state == "completed":
                self._retire_execution(record)
                return self._result(job_id, PRRepairPublicationDisposition.PUBLISHED, candidate)
            return self._result(job_id, PRRepairPublicationDisposition.REFUSED, candidate, "settled job lacks complete publication receipts")

        observed = self._publication_target(record, manifest, candidate)
        if not self._matches_target(observed, manifest, candidate=candidate):
            return self._finish_terminal(record, PRRepairPublicationDisposition.STALE, "PR target or publication ownership changed", candidate)

        if not candidate:
            refusal = self._new_effect_refusal(record, candidate, workspace=workspace, source_head=manifest.head_sha, base_head=manifest.base_sha)
            if refusal is not None:
                return refusal
            try:
                outcome = self._commit(claim, manifest, verified.artifact_id, prepared_environment)
            except PRRepairWorkspaceError as exc:
                if commit_effect is None or commit_effect.state != "pending":
                    raise
                return PRRepairPublicationResult(job_id, PRRepairPublicationDisposition.PENDING, diagnostic=str(exc), retry_error=exc, indeterminate_commit=True)
            if isinstance(outcome, PRRepairPublicationResult):
                return outcome
            candidate = outcome
            if not candidate:
                return self._result(job_id, PRRepairPublicationDisposition.NO_CHANGE, diagnostic="artifact contains no CI edit")

        push = self._store.get_effect_strict(job_id, record.execution_incarnation, "push")
        if push is None:
            refusal = self._new_effect_refusal(record, candidate, workspace=workspace, source_head=manifest.head_sha, base_head=manifest.base_sha)
            if refusal is not None:
                return refusal
            # Re-observe immediately before claiming the single send permission.
            observed = self._publication_target(record, manifest, candidate)
            if not self._matches_target(observed, manifest) or observed.head_sha != manifest.head_sha:
                return self._finish_terminal(record, PRRepairPublicationDisposition.STALE, "remote head changed before push", candidate)
            intent = self._store.claim_effect_intent_if_absent(
                claim,
                "push",
                self._evidence(candidate_sha=candidate, expected_head=manifest.head_sha, head_ref=manifest.head_ref, artifact_id=verified.artifact_id),
            )
            if intent.inserted:
                result = git_push(cwd=str(workspace), remote="origin", branch=f"{candidate}:{manifest.head_ref}", expected_remote_sha=manifest.head_sha)
                if not result.success:
                    self._store.record_effect(claim, "push", "indeterminate", intent.effect.evidence)

        # Every retained intent, including the invocation that sent it, is
        # reconciled by observation.  H is intentionally not permission to retry.
        observed = self._publication_target(record, manifest, candidate)
        if observed.head_sha != candidate or not self._matches_target(observed, manifest, candidate=candidate):
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, candidate, "push outcome is not the exact candidate")
        if not self._store.record_effect(claim, "push", "completed", self._evidence(candidate_sha=candidate, head_ref=manifest.head_ref, artifact_id=verified.artifact_id)):
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, candidate, "publication receipt was not retained")
        if record.state is LocalJobState.RESULT_RECORDED and not self._store.mark_downstream_pending(claim):
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, candidate, "downstream state was not retained")
        record = self._store.get(job_id) or record
        claim = LocalJobClaim(record, True)
        retry = pr_resubmission_input(record)
        native_pr = retry is not None and retry.backend_type == OPENSANDBOX_PROVIDER
        if native_pr or (retry is None and record.backend_name == OPENSANDBOX_PROVIDER):
            try:
                record_session_repair_publication(record, ref=manifest.head_ref, admitted_head=manifest.head_sha, resulting_head=candidate, controller_verified_merge=manifest.completion_source == "controller_verified_merge")
            except (RuntimeError, ValueError, OSError):
                return self._result(job_id, PRRepairPublicationDisposition.PENDING, candidate, "broker repair publication receipt is unconfirmed")
        if native_pr and not self._store.record_effect(claim, "opensandbox_pr_publication", "completed", candidate):
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, candidate, "native PR publication checkpoint is pending")
        wake = self._store.get_effect_strict(job_id, record.execution_incarnation, "ci_wake")
        if wake is None or wake.state != "completed":
            identity = self._evidence(repository=record.repository, pr_number=record.target_number, head_sha=candidate)
            self._store.claim_effect_intent_if_absent(claim, "ci_wake", identity)
            if not self._wake(record.repository, record.target_number, candidate):
                return self._result(job_id, PRRepairPublicationDisposition.PENDING, candidate, "new-head invalidation is pending")
            if not self._store.record_effect(claim, "ci_wake", "completed", identity):
                return self._result(job_id, PRRepairPublicationDisposition.PENDING, candidate, "wake acknowledgement was not retained")
        if record.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING and not self._store.settle(claim, "exact PR repair publication completed"):
            return self._result(job_id, PRRepairPublicationDisposition.PENDING, candidate, "job settlement is pending")
        self._retire_execution(self._store.get(job_id) or record)
        return self._result(job_id, PRRepairPublicationDisposition.PUBLISHED, candidate)

    def _new_effect_refusal(self, record: LocalJobRecord, candidate: str, *, workspace: Path, source_head: str, base_head: str) -> PRRepairPublicationResult | None:
        if self._new_effect_authorizer is not None:
            decision = self._new_effect_authorizer(record.repository, record.target_number)
            if not decision.allowed:
                disposition = PRRepairPublicationDisposition.REFUSED if decision.stopped else PRRepairPublicationDisposition.PENDING
                return self._result(record.job_id, disposition, candidate, decision.reason)
        local_guard = assess_local_pr_automation(record.repository, record.target_number, workspace, source_head, candidate or "HEAD", exclude_base_head=base_head)
        if local_guard is not None:
            disposition = PRRepairPublicationDisposition.REFUSED if local_guard.stopped else PRRepairPublicationDisposition.PENDING
            return self._result(record.job_id, disposition, candidate, local_guard.reason)
        return None

    def _retire_execution(self, record: LocalJobRecord) -> None:
        if self._finish_execution is not None and record.implementation_execution_id:
            self._finish_execution(record)

    def _finish_terminal(
        self,
        record: LocalJobRecord,
        disposition: PRRepairPublicationDisposition,
        diagnostic: str,
        candidate: str = "",
    ) -> PRRepairPublicationResult:
        """Settle terminal repair work before releasing its exact execution."""
        claim = LocalJobClaim(record, True)
        if record.state is LocalJobState.RESULT_RECORDED:
            if not self._store.mark_downstream_pending(claim):
                return self._result(record.job_id, PRRepairPublicationDisposition.PENDING, candidate, "terminal disposition retention is pending")
            record = self._store.get(record.job_id) or record
            claim = LocalJobClaim(record, True)
        if record.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING:
            if not self._store.settle(claim, diagnostic):
                return self._result(record.job_id, PRRepairPublicationDisposition.PENDING, candidate, "terminal job settlement is pending")
            record = self._store.get(record.job_id) or record
        if record.state is not LocalJobState.SETTLED:
            return self._result(record.job_id, PRRepairPublicationDisposition.PENDING, candidate, "terminal job state is unavailable")
        self._retire_execution(record)
        return self._result(record.job_id, disposition, candidate, diagnostic)

    @staticmethod
    def commit_environment(repository: str, workspace: Path) -> tuple[dict[str, str], str]:
        metadata = load_pr_repair_git_identity(repository, workspace=workspace)
        identity = resolve_controller_git_identity(repository)
        if not isinstance(identity, ControllerGitIdentity) or identity.repository != repository:
            raise ControllerGitIdentityError("No verified identity for the repair repository")
        env = metadata.env() if metadata else identity.env()
        expected = f"{metadata.name} <{metadata.email}>" if metadata else f"{identity.login} <{identity.email}>"
        for role in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            try:
                result = subprocess.run(["git", "var", role], cwd=workspace, env=env, capture_output=True, text=True)
            except (OSError, UnicodeError):
                raise ControllerGitIdentityError(f"Cannot inspect {role}") from None
            if result.returncode or result.stdout.strip().rsplit(" ", 2)[0] != expected:
                raise ControllerGitIdentityError(f"Git did not confirm repair attribution for {role}")
        attribution = json.dumps([asdict(identity), expected], sort_keys=True)
        return env, hashlib.sha256(attribution.encode()).hexdigest()

    def _ci_workspace_binding(self, record: LocalJobRecord, manifest: PRRepairResultManifest) -> tuple[object, ...]:
        workspace = Path(record.workspace_path)
        root = workspace.parent.stat(follow_symlinks=False)
        checkout = workspace.stat(follow_symlinks=False)
        git_dir = (workspace / ".git").stat(follow_symlinks=False)
        anchor = self._store.workspace_ownership_anchor(record)
        authority = self._store.get_pr_repair_claim(record.job_id)
        if (
            authority is None
            or record.upstream_incarnation != manifest.upstream_incarnation
            or record.source_ref != authority.workspace_source_ref
            or record.source_commit != manifest.head_sha
            or record.owner_incarnation != manifest.upstream_incarnation
            or record.workspace_path != manifest.workspace
            or not stat.S_ISDIR(root.st_mode)
            or root.st_uid != os.geteuid()
            or stat.S_IMODE(root.st_mode) != 0o700
            or (root.st_dev, root.st_ino) != (record.workspace_device, record.workspace_inode)
            or not verify_ownership(workspace.parent, anchor, record.job_id, record.execution_incarnation)
            or workspace.resolve() != workspace
            or (workspace / ".git").is_symlink()
            or self._git(workspace, "rev-parse", "--absolute-git-dir") != str(workspace / ".git")
            or self._git(workspace, "symbolic-ref", "HEAD") != f"refs/heads/{record.work_branch}"
            or self._git(workspace, "rev-parse", "HEAD") != manifest.head_sha
            or self._git(workspace, "remote", "get-url", "--push", "origin") != manifest.remote
            or self._workspace._merge_head(workspace)
            or manifest.merge_head
        ):
            raise PRRepairWorkspaceError("CI commit workspace authority changed")
        # A runner may advance RESULT_RECORDED to DOWNSTREAM_EFFECTS_PENDING
        # between observations. Bind immutable ownership, not scheduler state.
        owner = (record.job_id, record.execution_incarnation, record.implementation_execution_id, record.owner_incarnation, record.owner_generation, record.runner_owner, record.input_identity)
        location = (record.workspace_path, record.work_branch, anchor, root.st_dev, root.st_ino, checkout.st_dev, checkout.st_ino, git_dir.st_dev, git_dir.st_ino)
        return owner, asdict(authority), location

    def _ci_preparation(self, record: LocalJobRecord, manifest: PRRepairResultManifest, attribution: str, tree: str) -> str:
        binding = json.dumps([*self._ci_workspace_binding(record, manifest), attribution], sort_keys=True)
        return self._evidence(phase="prepared", artifact_id=record.result_reference, expected_parents=[manifest.head_sha], tree=tree, binding=hashlib.sha256(binding.encode()).hexdigest())

    def _check_commit_files(self, workspace: Path, changed: list[str]) -> None:
        if self._git(workspace, "ls-files", "-u"):
            raise PRRepairWorkspaceError("unresolved index entries remain")
        for name in changed:
            path = workspace / name
            if path.is_file() and not path.is_symlink():
                try:
                    contents = path.read_text(errors="strict")
                except (OSError, UnicodeError) as exc:
                    raise PRRepairWorkspaceError(f"cannot inspect changed file {name}") from exc
                if any(marker in contents for marker in ("<<<<<<<", "=======", ">>>>>>>")):
                    raise PRRepairWorkspaceError(f"unresolved conflict marker in {name}")

    def _commit(self, claim: LocalJobClaim, manifest: PRRepairResultManifest, artifact_id: str, prepared_environment: tuple[dict[str, str], str] | None = None) -> str | PRRepairPublicationResult:
        workspace = Path(manifest.workspace)
        changed = [name for name, _identity in manifest.changed_files]
        if not changed and claim.record.kind is LocalJobKind.PR_CI_FAILURE:
            self._store.record_effect(claim, "commit", "skipped", self._evidence(artifact_id=artifact_id, reason="no_change"))
            return ""
        self._check_commit_files(workspace, changed)
        parents = [manifest.head_sha]
        if claim.record.kind is LocalJobKind.PR_MERGE_CONFLICT:
            if manifest.merge_head != manifest.base_sha:
                raise PRRepairWorkspaceError("merge artifact lost retained base lineage")
            parents.append(manifest.base_sha)
        record = claim.record
        ci = record.kind is LocalJobKind.PR_CI_FAILURE
        prior = self._store.get_effect_strict(record.job_id, record.execution_incarnation, "commit")
        if prior is not None and (not ci or prior.state != "pending" or self._decode(prior.evidence).get("phase") != "prepared"):
            raise PRRepairWorkspaceError("commit intent is ambiguous and cannot be replayed")
        commit_env, attribution = prepared_environment or self.commit_environment(record.repository, workspace)
        intent_evidence = self._evidence(artifact_id=artifact_id, expected_parents=parents, changed_files=changed, head_ref=manifest.head_ref)
        if not ci and not self._store.claim_effect_intent_if_absent(claim, "commit", intent_evidence).inserted:
            raise PRRepairWorkspaceError("commit intent is ambiguous and cannot be replayed")
        # Stage CI before recording preparation. Recovery must inspect the
        # retained index without resetting it. Never reset conflict MERGE_HEAD.
        if prior is None:
            if ci:
                self._git(workspace, "reset", "--mixed", "HEAD")
            if changed:
                self._git(workspace, "add", "-A", "--", *changed)
        staged_tree = self._git(workspace, "write-tree")
        if not self._workspace.matches_result_tree(workspace, staged_tree, manifest):
            raise PRRepairWorkspaceError("staged tree does not match authenticated output")
        if ci:
            prepared = self._ci_preparation(record, manifest, attribution, staged_tree)
            if prior is None:
                if not self._store.claim_effect_intent_if_absent(claim, "commit", prepared).inserted:
                    raise PRRepairWorkspaceError("CI commit preparation contested")
            elif prior.evidence != prepared:
                raise PRRepairWorkspaceError("CI commit preparation no longer matches")
            else:
                observed = self._publication_target(record, manifest, "")
                if not self._matches_target(observed, manifest):
                    raise PRRepairWorkspaceError("CI recovery target changed")
                artifact = self._store.get_execution_result_artifact(record.job_id, record.execution_incarnation)
                if artifact is None or artifact.artifact_id != artifact_id or self._workspace.revalidate_result(record, artifact).manifest != manifest:
                    raise PRRepairWorkspaceError("CI recovery artifact changed")
                if self._git(workspace, "write-tree") != staged_tree or self._ci_preparation(record, manifest, attribution, staged_tree) != prepared:
                    raise PRRepairWorkspaceError("CI recovery workspace changed")
                # Target identity alone cannot reveal a pause or stop during recovery.
                refusal = self._new_effect_refusal(record, "", workspace=workspace, source_head=manifest.head_sha, base_head=manifest.base_sha)
                if refusal is not None:
                    return refusal
            # Once consumed, even a crash before exec is indeterminate.
            if not self._store.authorize_ci_commit_dispatch(claim, prepared, intent_evidence):
                raise PRRepairWorkspaceError("CI commit dispatch contested or downstream effect exists")
        try:
            result = git_commit_with_retry(f"Auto-Coder: repair PR #{manifest.pr_number}", cwd=str(workspace), max_retries=0, allow_repair=False, commit_env=commit_env)
        except Exception:
            raise PRRepairWorkspaceError("strict repair commit outcome is uncertain") from None
        if not result.success:
            raise PRRepairWorkspaceError("strict repair commit outcome is uncertain")
        candidate = self._git(workspace, "rev-parse", "HEAD")
        actual_parents = self._git(workspace, "show", "-s", "--format=%P", candidate).split()
        if actual_parents != parents or tuple(sorted(self._workspace._files(workspace).items())) != manifest.workspace_files or not self._workspace.matches_result_tree(workspace, candidate, manifest):
            raise PRRepairWorkspaceError("commit hooks changed authenticated output or ancestry")
        if not self._store.record_effect(claim, "commit", "completed", self._evidence(candidate_sha=candidate, artifact_id=artifact_id, expected_parents=parents)):
            raise PRRepairWorkspaceError("candidate checkpoint was not retained")
        return candidate

    def resume_all(self, repository: str) -> tuple[PRRepairPublicationResult, ...]:
        jobs = (job for job in self._store.discover_unsettled() if job.repository == repository and job.kind in {LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_MERGE_CONFLICT} and job.state in {LocalJobState.RESULT_RECORDED, LocalJobState.DOWNSTREAM_EFFECTS_PENDING})
        return tuple(self.finalize(job.job_id) for job in jobs)
