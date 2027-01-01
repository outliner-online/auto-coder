"""Publication-free durable execution of an admitted local conflict repair."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .conflict_resolver import ConflictInspection, inspect_conflicts
from .execution_trace import Outcome, get_trace_collector
from .local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobRecord, LocalJobResultArtifact, LocalJobStore
from .local_job_runner import LocalConflictBaseSuperseded, LocalJobExecutionResult, LocalJobProviderEntryRefused
from .local_llm_observability import observe_local_llm_call
from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContract, ManagedImplementationContracts
from .muse_background_observation import bind_muse_job_observation
from .opensandbox_ci_repair import original_publication, resolve_session_publication
from .opensandbox_issue import OPENSANDBOX_PROVIDER, invoke_opensandbox_issue
from .pr_repair_workspace import PRRepairSource, PRRepairWorkspaceError, PRRepairWorkspaceProducer
from .prompt_loader import render_prompt

MetadataReader = Callable[[str, int], dict[str, Any]]
RouteAuthority = Callable[[LocalJobRecord, dict[str, Any]], bool]
RemediationAuthority = Callable[[LocalJobRecord, dict[str, Any]], bool]
ConflictEditor = Callable[[str, Path], str]
EditorFactory = Callable[[str, LocalJobRecord], ConflictEditor]


@dataclass(frozen=True)
class MergePreparation:
    conflicted: bool
    inspection: ConflictInspection
    already_up_to_date: bool = False


def _classify_editor_output(response: str) -> InvocationOutcome:
    """Accept only the backend's unambiguous success protocol."""
    stripped = response.strip()
    lines = tuple(line.strip() for line in stripped.splitlines() if line.strip())
    if not stripped:
        return InvocationOutcome.FAILED
    if "CANNOT_FIX" in stripped.upper():
        return InvocationOutcome.CANNOT_FIX
    if len(lines) != 1 or not lines[0].startswith("ACTION_SUMMARY:") or not lines[0][len("ACTION_SUMMARY:") :].strip():
        return InvocationOutcome.FAILED
    return InvocationOutcome.COMPLETED


class LocalConflictRepairJobAdapter:
    """Turn a retained H/B claim into immutable, nonpublishing result evidence."""

    def __init__(
        self,
        store: LocalJobStore,
        source: PRRepairSource,
        metadata_reader: MetadataReader,
        route_authority: RouteAuthority,
        remediation_authority: RemediationAuthority,
        editor_factory: EditorFactory,
        *,
        workspace_producer: PRRepairWorkspaceProducer | None = None,
        github: Any = None,
    ) -> None:
        self._store = store
        self._source = source
        self._metadata_reader = metadata_reader
        self._route_authority = route_authority
        self._remediation_authority = remediation_authority
        self._editor_factory = editor_factory
        self._github = github
        self._workspaces = workspace_producer or PRRepairWorkspaceProducer(store)

    def _authorized(self, job: LocalJobRecord) -> tuple[bool, dict[str, Any]]:
        authority = self._store.get_pr_repair_claim(job.job_id)
        if authority is None or job.kind is not LocalJobKind.PR_MERGE_CONFLICT:
            return False, {}
        try:
            metadata = self._metadata_reader(job.repository, job.target_number)
            head, base = metadata.get("head") or {}, metadata.get("base") or {}
            same_base_branch = str((base.get("repo") or {}).get("full_name") or "") == authority.base_repository and str(base.get("ref") or "") == authority.base_ref
            live = str(metadata.get("state") or "").lower() == "open" and not bool(metadata.get("merged") or metadata.get("merged_at"))
            observed_tip = str(base.get("sha") or base.get("identity") or "")
            if live and same_base_branch and observed_tip != authority.base_identity and re.fullmatch(r"[0-9a-f]{40}", observed_tip) and observed_tip != "0" * 40:
                raise LocalConflictBaseSuperseded(observed_tip)
            same_head = str((head.get("repo") or {}).get("full_name") or "") == authority.head_repository and str(head.get("ref") or "") == authority.head_ref and str(head.get("sha") or "") == authority.head_sha
            return live and same_base_branch and same_head and observed_tip == authority.base_identity and self._route_authority(job, metadata) and self._remediation_authority(job, metadata), metadata
        except LocalConflictBaseSuperseded:
            raise
        except Exception:
            return False, {}

    def authorize_provider_entry(self, job: LocalJobRecord) -> bool:
        allowed, _ = self._authorized(job)
        if allowed:
            ManagedImplementationContracts(self._github).resolve_repair(job.repository, job.target_number, job.adopted_specification_id)
        return allowed

    @staticmethod
    def _git(root: Path, *args: str, umask: int = -1) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, umask=umask)

    @classmethod
    def _prepare_merge(cls, root: Path, base_sha: str) -> MergePreparation:
        # A merge writes identity-bearing metadata even with --no-commit on
        # some Git versions. Keep the deterministic controller identity local
        # to this invocation instead of mutating repository configuration.
        merge = cls._git(
            root,
            "-c",
            "user.name=Auto-Coder",
            "-c",
            "user.email=auto-coder@localhost",
            "merge",
            "--no-commit",
            "--no-ff",
            base_sha,
            # Like checkout, merge can materialize new files inside the
            # producer-owned 0700 directory. Preserve exact Git tree modes.
            umask=0o022,
        )
        merge_head = cls._git(root, "rev-parse", "--verify", "MERGE_HEAD^{commit}")
        if merge.returncode == 0 and merge_head.returncode and cls._git(root, "merge-base", "--is-ancestor", base_sha, "HEAD").returncode == 0:
            inspection = inspect_conflicts(root)
            if inspection.complete and not inspection.unmerged_paths and not inspection.marker_paths:
                return MergePreparation(False, inspection, already_up_to_date=True)
        if merge_head.returncode or merge_head.stdout.strip() != base_sha:
            detail = merge.stderr.strip() or merge_head.stderr.strip()
            raise PRRepairWorkspaceError(f"merge attempt lacks retained base lineage: {detail}")
        inspection = inspect_conflicts(root)
        if not inspection.complete:
            raise PRRepairWorkspaceError(inspection.reason)
        conflicted = bool(inspection.unmerged_paths)
        if merge.returncode and not conflicted:
            raise PRRepairWorkspaceError("merge failed without an observable conflict")
        if conflicted:
            staged = cls._git(root, "add", "-A")
            if staged.returncode:
                raise PRRepairWorkspaceError(staged.stderr.strip() or "failed to retain conflict snapshot")
            staged_inspection = inspect_conflicts(root)
            if not staged_inspection.complete or not staged_inspection.marker_paths:
                raise PRRepairWorkspaceError("staged conflict snapshot lost its marker contents")
            inspection = staged_inspection
        return MergePreparation(conflicted, inspection)

    @staticmethod
    def _prompt(job: LocalJobRecord, metadata: dict[str, Any], conflict_info: str, contract: ManagedImplementationContract | None = None) -> str:
        base = metadata.get("base") or {}
        return render_prompt(
            "pr.merge_conflict_resolution",
            base_branch=str(base.get("ref") or ""),
            pr_number=job.target_number,
            pr_title=str(metadata.get("title") or "Unknown"),
            pr_body=str(metadata.get("body") or "")[:500],
            conflict_info=conflict_info,
            commit_log="(Captured exact-head merge job)",
            linked_issues_context=contract.render() if contract else "",
        )

    def invoke_at_provider_entry(self, job: LocalJobRecord, checkpoint: Callable[[], bool]) -> LocalJobExecutionResult:
        from .pr_processing_evidence import begin_invocation_observation, observed_invocations

        begin_invocation_observation()
        claim = LocalJobClaim(job, True)
        try:
            prepared = self._workspaces.prepare(claim, self._source)
            merge = self._prepare_merge(prepared.workspace, prepared.authority.base_identity)
            try:
                contract = ManagedImplementationContracts(self._github).resolve_repair(job.repository, job.target_number, job.adopted_specification_id)
            except ManagedContractUnavailable as exc:
                raise LocalJobProviderEntryRefused(str(exc)) from exc
            allowed, metadata = self._authorized(job)
            if not allowed:
                raise LocalJobProviderEntryRefused("exact PR/base authority changed before editor entry")
            if merge.already_up_to_date:
                return LocalJobExecutionResult(InvocationOutcome.NO_CHANGE, prepared.authority.base_identity, "verified base tip is already contained in the PR head")
            retained = prepared.authority
            source = None
            if job.backend_name == OPENSANDBOX_PROVIDER and (merge.conflicted or job.opensandbox_route):
                try:
                    source = resolve_session_publication(self._store, job, github=self._github, head_repository=retained.head_repository, head_ref=retained.head_ref, head_sha=retained.head_sha, base_sha=retained.base_identity, conflict=True)
                except (RuntimeError, ValueError, OSError) as exc:
                    raise LocalJobProviderEntryRefused("OpenSandbox conflict source is unavailable") from exc
            if not merge.conflicted:
                if merge.inspection.marker_paths:
                    manifest = self._workspaces.capture_result(
                        claim,
                        prepared,
                        InvocationOutcome.FAILED,
                        "clean merge contains conflict-marker content",
                        completion_source="controller_verified_merge",
                    )
                    return LocalJobExecutionResult(InvocationOutcome.FAILED, manifest.to_json(), "marker-bearing clean merge is nonpublishing")
                manifest = self._workspaces.capture_result(claim, prepared, InvocationOutcome.COMPLETED, "clean exact-head merge", completion_source="controller_verified_merge")
                return LocalJobExecutionResult(InvocationOutcome.COMPLETED, manifest.to_json(), "clean merge; editor not entered")

            if source is None:
                editor = self._editor_factory(job.backend_name, job)
            if not checkpoint():
                raise LocalJobProviderEntryRefused("provider-entry checkpoint failed")
            observed_job = self._store.get(job.job_id)
            if observed_job is None or observed_job.execution_incarnation != job.execution_incarnation or observed_job.runner_owner != job.runner_owner:
                raise RuntimeError("conflict repair job changed before execution")
            prompt = self._prompt(job, metadata, "\n".join(merge.inspection.marker_paths), contract)
            if source is not None:
                publication = source.publication

                def authorize_repair() -> bool:
                    return self._store.get(job.job_id) == observed_job and self._store.get_pr_repair_claim(job.job_id) == retained and original_publication(self._store, job, retained.head_repository, retained.head_ref) == publication and self.authorize_provider_entry(job)

                trace = get_trace_collector().start_execution(job.repository, "pr", job.target_number, origin="local-backend", stage_id="pr.execution", label="OpenSandbox merge-conflict execution", facts={"job_id": job.job_id, "source_commit": retained.head_sha})
                with trace, observe_local_llm_call(backend=OPENSANDBOX_PROVIDER, backend_type=OPENSANDBOX_PROVIDER, provider="codex", model=None, invocation_id=job.execution_incarnation, continuation=True, is_noedit=False):
                    response = invoke_opensandbox_issue(observed_job, prepared.workspace, prompt, repair=source, authorize_repair=authorize_repair).output
                    trace.set_outcome(Outcome.COMPLETED)
            else:
                with bind_muse_job_observation(self._store, observed_job, job.runner_owner):
                    response = editor(prompt, prepared.workspace)
            outcome = _classify_editor_output(response or "")
            if outcome is not InvocationOutcome.COMPLETED:
                manifest = self._workspaces.capture_result(claim, prepared, outcome, response or "missing model output", editing_invocations=observed_invocations())
                return LocalJobExecutionResult(outcome, manifest.to_json(), "nonpublishing editor outcome")
            staged = self._git(prepared.workspace, "add", "-A")
            inspection = inspect_conflicts(prepared.workspace)
            if staged.returncode or not inspection.complete or inspection.unmerged_paths or inspection.marker_paths:
                manifest = self._workspaces.capture_result(claim, prepared, InvocationOutcome.FAILED, response, editing_invocations=observed_invocations())
                return LocalJobExecutionResult(InvocationOutcome.FAILED, manifest.to_json(), inspection.reason or "unresolved conflict state")
            manifest = self._workspaces.capture_result(claim, prepared, InvocationOutcome.COMPLETED, response, editing_invocations=observed_invocations())
            return LocalJobExecutionResult(InvocationOutcome.COMPLETED, manifest.to_json(), "resolution ready for downstream publication")
        except (LocalConflictBaseSuperseded, LocalJobProviderEntryRefused):
            raise
        except Exception as exc:
            return LocalJobExecutionResult(InvocationOutcome.FAILED, f"{type(exc).__name__}: {exc}", "conflict workspace preparation failed")

    def cleanup_released_workspaces(self) -> None:
        self._workspaces.cleanup_released_workspaces()

    def invoke(self, job: LocalJobRecord) -> LocalJobExecutionResult:
        raise RuntimeError("conflict repair requires the provider-entry checkpoint")

    def validate_controller_completion(self, job: LocalJobRecord, artifact: LocalJobResultArtifact) -> bool:
        if artifact.outcome is InvocationOutcome.SUPERSEDED:
            return self._store.valid_conflict_supersession(job, artifact)
        try:
            verified = self._workspaces.revalidate_result(job, artifact)
            return verified.manifest.completion_source == "controller_verified_merge"
        except PRRepairWorkspaceError:
            return False


def build_conflict_editor(backend_name: str, job: LocalJobRecord) -> ConflictEditor:
    """Capture the admitted backend without enabling automatic session resume."""
    from .cli_helpers import build_backend_manager, get_llm_config
    from .llm_backend_config import active_repo_context
    from .utils import bind_command_execution_cwd, reset_command_execution_cwd

    with active_repo_context(job.repository):
        config = get_llm_config()
        provider: str | None
        try:
            provider = config.resolve_backend_type(backend_name)
        except ValueError:
            # Let the existing factory report an invalid local configuration.
            provider = None
        if provider == OPENSANDBOX_PROVIDER:
            raise LocalJobProviderEntryRefused(f"Local conflict backend '{backend_name}' now resolves to OpenSandbox")
        manager = build_backend_manager(
            selected_backends=[backend_name],
            primary_backend=backend_name,
            models={backend_name: config.get_model_for_backend(backend_name) or backend_name},
            automatic_session_resume=False,
            config=config,
        )

    def edit(prompt: str, root: Path) -> str:
        from .pr_processing_evidence import record_editing_invocation

        with active_repo_context(job.repository):
            token = bind_command_execution_cwd(str(root))
            try:
                response = manager.run_prompt(prompt)
                record_editing_invocation(manager, "local-conflict-repair", job.repository)
                return response
            finally:
                reset_command_execution_cwd(token)

    return edit
