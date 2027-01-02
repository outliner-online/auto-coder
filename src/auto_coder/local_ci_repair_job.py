"""Durable, publication-free execution adapter for admitted local CI repairs."""

from __future__ import annotations

import json
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterator

from .ci_observation import ObservationSubject
from .ci_repair_authority import CIRepairAuthority
from .ci_repair_diagnostics import CIRepairDiagnostics, collect_ci_repair_diagnostics
from .local_ci_repair_execution import (
    CI_NO_CHANGE,
    CorrectionPorts,
    LocalCIRepairRequest,
    LocalCIRepairResult,
    execute_correction_without_publication,
)
from .local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobKind, LocalJobRecord, LocalJobStore
from .local_job_runner import LocalJobExecutionResult, LocalJobProviderEntryRefused
from .local_llm_observability import observe_local_llm_call
from .managed_implementation_contract import ManagedImplementationContract, ManagedImplementationContracts, reuse_verified_implementation_artifacts
from .muse_background_observation import bind_muse_job_observation
from .opensandbox_ci_repair import original_publication, repair_history, require_session_target, resolve_native_pr_session, resolve_session_publication
from .opensandbox_issue import OPENSANDBOX_PROVIDER, OpenSandboxStartRefused, invoke_opensandbox_issue, opensandbox_issue_owner, retained_issue_handoff
from .opensandbox_session_binding import SessionPublication
from .pr_processing_evidence import EditingInvocationEvidence, begin_invocation_observation, observed_invocations, record_confirmed_editing_invocation
from .pr_repair_workspace import PreparedPRRepairWorkspace, PRRepairSource, PRRepairWorkspaceProducer
from .prompt_loader import render_prompt
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrPurpose


@dataclass(frozen=True)
class DurableCICorrection:
    """Workspace-bound inputs for the existing focused correction loop."""

    request: LocalCIRepairRequest
    diagnostics: str
    failed_tests: list[str] | None
    ports: CorrectionPorts
    extract_failed_tests: Callable[[str], list[str]]
    execution_context: Callable[[], AbstractContextManager[object]] = nullcontext
    initial_reads: ExitStack = field(default_factory=ExitStack)
    controller_ci_authority: Callable[[], bool] | None = None
    cloud_metadata: dict | None = None

    @contextmanager
    def entry_reads(self) -> Iterator[None]:
        """Close on refusal or at initial rendering, whichever comes first."""
        with self.initial_reads:
            self.initial_reads.enter_context(reuse_verified_implementation_artifacts())
            yield


@dataclass(frozen=True)
class LocalCIRepairJobPorts:
    """Production seams whose implementations retain GitHub/backend ownership."""

    source: Callable[[LocalJobRecord], PRRepairSource]
    github_client: Callable[[LocalJobRecord], object]
    authority: Callable[[object, str, int, str], AbstractContextManager[CIRepairAuthority]]
    local_route: Callable[[LocalJobRecord, dict[str, object]], bool]
    correction: Callable[[LocalJobRecord, PreparedPRRepairWorkspace], DurableCICorrection | None]


class LocalCIRepairJobAdapter:
    """Execute exactly one retained CI job in its private workspace.

    Preparation is read-only.  The final PR/CI read, durable entry checkpoint,
    and first editing call occur under the same invalidation fence.
    """

    def __init__(self, store: LocalJobStore, workspace: PRRepairWorkspaceProducer, ports: LocalCIRepairJobPorts) -> None:
        self._store = store
        self._workspace = workspace
        self._ports = ports

    def _claim(self, job: LocalJobRecord) -> LocalJobClaim:
        current = self._store.get(job.job_id)
        if current is None or current.execution_incarnation != job.execution_incarnation or current.runner_owner != job.runner_owner:
            raise LocalJobProviderEntryRefused("retained CI job ownership changed")
        return LocalJobClaim(current, True)

    def authorize_provider_entry(self, job: LocalJobRecord) -> bool:
        claim = self._store.get_pr_repair_claim(job.job_id)
        return bool(job.kind is LocalJobKind.PR_CI_FAILURE and claim is not None and claim.upstream_incarnation == job.upstream_incarnation)

    def cleanup_released_workspaces(self) -> None:
        self._workspace.cleanup_released_workspaces()

    def invoke(self, job: LocalJobRecord) -> LocalJobExecutionResult:
        raise LocalJobProviderEntryRefused("CI repair entry requires the runner checkpoint callback")

    def _verify_retained_provider(self, job: LocalJobRecord, session: bool) -> None:
        from .issue_job_finalizer import IssueJobFinalizer
        from .issue_publication_recovery import is_local_job_publication_key

        owners = self._store.issue_publications(job.repository, job.target_number)
        if session != any(owner.backend_name == OPENSANDBOX_PROVIDER or opensandbox_issue_owner(owner) for owner in owners):
            raise LocalJobProviderEntryRefused("exact OpenSandbox CI repair route changed")
        if not session:
            for owner in owners:
                binding = self._store.get_effect_strict(owner.job_id, owner.execution_incarnation, "opensandbox_session")
                if binding and binding.state == "completed" and binding.evidence.startswith(f"{job.target_number}:"):
                    raise LocalJobProviderEntryRefused("exact OpenSandbox CI repair route changed")
        # A confirmed role can precede the effects that index a publication by PR.
        located = IssueJobFinalizer.publication_ledger(job.repository, self._store).get_by_pr(job.target_number)
        if located.disposition in (WorkflowBindingDisposition.CONFLICT, WorkflowBindingDisposition.UNAVAILABLE):
            raise LocalJobProviderEntryRefused("exact CI repair publication role is unavailable")
        role = located.binding
        if role and role.purpose == WorkflowPrPurpose.IMPLEMENTATION.value and is_local_job_publication_key(role.publication_attempt):
            publication_job = self._store.get(role.publication_attempt)
            if publication_job is None or (publication_job.repository, publication_job.kind, (publication_job.target_number,)) != (job.repository, LocalJobKind.ISSUE_IMPLEMENTATION, role.members):
                raise LocalJobProviderEntryRefused("exact CI repair publication provider is unavailable")
            handoff = retained_issue_handoff(publication_job)
            if handoff is None:
                raise LocalJobProviderEntryRefused("exact CI repair publication provider is unavailable")
            if session != (handoff.provider == OPENSANDBOX_PROVIDER):
                raise LocalJobProviderEntryRefused("exact OpenSandbox CI repair route changed")

    def invoke_at_provider_entry(self, job: LocalJobRecord, checkpoint: Callable[[], bool]) -> LocalJobExecutionResult:
        from .cloud_pr_followup import ci_evidence, follows_pr_head
        from .operator_followup import ci_followup_input, pr_resubmission_input

        begin_invocation_observation()
        claim = self._claim(job)
        retained = self._store.get_pr_repair_claim(job.job_id)
        if retained is None or not retained.failed_check_identities:
            raise LocalJobProviderEntryRefused("retained CI failure authority is unavailable")
        retry = pr_resubmission_input(job)
        fresh_sandbox = retry is not None and retry.backend_type == OPENSANDBOX_PROVIDER
        sandbox = fresh_sandbox or (retry is None and job.backend_name == OPENSANDBOX_PROVIDER)
        try:
            if retry is not None:
                from .llm_backend_config import get_llm_config
                from .opensandbox_issue import opensandbox_development_worker, require_job_route
                from .operator_followup import pr_repair_backend_type

                if pr_repair_backend_type(get_llm_config(repo_name=job.repository), job.backend_name) != retry.backend_type:
                    raise LocalJobProviderEntryRefused("Selected PR repair backend type changed")
                if fresh_sandbox:
                    if not job.opensandbox_route or not opensandbox_development_worker():
                        raise LocalJobProviderEntryRefused("Fresh OpenSandbox repair lost its admitted development route")
                    require_job_route(job)
            else:
                self._verify_retained_provider(job, sandbox)
            prepared = self._workspace.prepare(claim, self._ports.source(job))
            cloud_ci = follows_pr_head(job)
            if cloud_ci:
                retained = prepared.authority
            if (sandbox or retry is not None) and cloud_ci:
                raise LocalJobProviderEntryRefused("Selected PR repair cannot reuse the original Cloud thread")
            correction = None if sandbox else self._ports.correction(job, prepared)
            github = self._ports.github_client(job)
        except Exception as exc:
            raise LocalJobProviderEntryRefused(f"CI repair preparation unavailable: {exc}") from exc
        if github is None or (not sandbox and (correction is None or correction.request.expected_head != retained.head_sha)):
            raise LocalJobProviderEntryRefused("captured backend or correction inputs are unavailable")

        controller_authority = correction.controller_ci_authority if correction is not None else None
        tested_head = retained.head_sha
        if cloud_ci:
            # Native failure evidence belongs to the tested revision, even
            # when the verified branch advanced before workspace preparation.
            try:
                captured = json.loads(json.loads(job.invocation_input)["invocation_input"])
                expected = ci_evidence(job.repository, captured["ci_tested_sha"], retained.failed_check_identities)
                if any(captured.get(k) != v for k, v in expected.items()):
                    raise ValueError("Captured CI evidence changed")
                tested_head = captured["ci_tested_sha"]
            except (KeyError, ValueError, TypeError) as exc:
                raise LocalJobProviderEntryRefused("Captured CI evidence is missing or inconsistent") from exc
        if cloud_ci and controller_authority is None:
            authority_context: AbstractContextManager[CIRepairAuthority | None] = nullcontext(None)
        else:
            authority_context = self._ports.authority(github, job.repository, job.target_number, retained.head_sha)

        def current_target(publication: SessionPublication | None = None) -> tuple[dict, ManagedImplementationContract | None]:
            try:
                contract = ManagedImplementationContracts(github).resolve_repair(job.repository, job.target_number, job.adopted_specification_id)
                if publication is not None:
                    metadata = require_session_target(github, job, publication, retained.head_sha, retained.base_identity)
                else:
                    metadata = github.get_pull_request_metadata_strict(job.repository, job.target_number)  # type: ignore[attr-defined]
                base = metadata.get("base") or {}
                head = metadata.get("head") or {}
                base_repo = (base.get("repo") or {}).get("full_name")
                exact_base = base_repo == retained.base_repository and base.get("ref") == retained.base_ref and (base.get("sha") or base.get("identity")) == retained.base_identity
                exact_head = (head.get("repo") or {}).get("full_name") == retained.head_repository and head.get("ref") == retained.head_ref and head.get("sha") == retained.head_sha
                open_pr = metadata.get("state") == "open" and not metadata.get("merged_at") and not metadata.get("merged")
                routed = exact_head and exact_base and open_pr and self._ports.local_route(job, metadata)
            except Exception as exc:
                raise LocalJobProviderEntryRefused(f"fresh PR route read unavailable: {exc}") from exc
            if not routed:
                raise LocalJobProviderEntryRefused("PR head, base, open state, or local repair route changed")
            return metadata, contract

        with ExitStack() as admission:
            authority = admission.enter_context(authority_context)
            if correction is not None:
                admission.enter_context(correction.entry_reads())
            if authority is not None and (not authority.allowed or authority.failure_identities != retained.failed_check_identities):
                raise LocalJobProviderEntryRefused(authority.reason or "selected CI failure generation changed")
            if controller_authority is not None:
                try:
                    allowed = controller_authority()
                except Exception as exc:
                    raise LocalJobProviderEntryRefused(f"Controller Cloud CI route unavailable: {exc}") from exc
                if not allowed:
                    raise LocalJobProviderEntryRefused("Controller Cloud CI route changed before entry")
            if not cloud_ci:
                metadata, contract = current_target()
            if sandbox:
                try:
                    if authority is None or authority.head_sha != retained.head_sha:
                        raise LocalJobProviderEntryRefused("Missing exact CI authority")
                    source = (
                        resolve_native_pr_session(self._store, job, github, retained.head_ref, retained.head_sha)
                        if fresh_sandbox
                        else resolve_session_publication(self._store, job, github=github, base_sha=retained.base_identity, head_repository=retained.head_repository, head_ref=retained.head_ref, head_sha=retained.head_sha)
                    )
                    subject = authority.snapshot.subject if authority.snapshot else None
                    if subject is None or subject.api_origin != "https://api.github.com" or (subject.repository, subject.pr_number, subject.head_sha) != (job.repository, job.target_number, retained.head_sha):
                        raise LocalJobProviderEntryRefused("Mismatched CI observation")
                    diagnostics = collect_ci_repair_diagnostics(github, subject, retained.failed_check_identities, metadata, authority)
                    if fresh_sandbox:
                        task = render_prompt("opensandbox.fresh_ci_task", include_header=False, pr=job.target_number, head=retained.head_sha, contract=contract.render() if contract else "")
                    else:
                        task = render_prompt("opensandbox.session_ci_task", include_header=False, pr=job.target_number, head=retained.head_sha)
                    prompt = render_prompt("opensandbox.ci_repair", include_header=False, task=task, repository=job.repository, evidence=diagnostics.render(subject.head_sha, retained.failed_check_identities))
                    followup = ci_followup_input(job)
                    if followup:
                        prompt = render_prompt("opensandbox.repair_followup", include_header=False, task=prompt, instruction=followup[1])
                except Exception as exc:
                    raise LocalJobProviderEntryRefused("OpenSandbox publication or CI repair inputs are unavailable") from exc
                if not checkpoint():
                    raise LocalJobProviderEntryRefused("provider-entry checkpoint failed")
                execution = self._claim(job).record
                if not execution.provider_entered or execution.source_commit != retained.head_sha or Path(execution.workspace_path).resolve() != prepared.workspace:
                    raise RuntimeError("OpenSandbox CI repair workspace or checkpoint changed")
                # Export can be slow. Release the original CI read phase and hold
                # a new one from the final failure check through broker entry.
                admission.close()

                def authorize_repair() -> bool:
                    if self._store.get(job.job_id) != execution or self._store.get_pr_repair_claim(job.job_id) != retained:
                        return False
                    if fresh_sandbox and resolve_native_pr_session(self._store, job, github, retained.head_ref, retained.head_sha) != source:
                        return False
                    if source and not fresh_sandbox and (original_publication(self._store, job, retained.head_repository, retained.head_ref) != source.publication or repair_history(self._store, job, source.publication) != source.history):
                        return False
                    if diagnostics.current is not None and not diagnostics.current():
                        return False
                    current_target(source.publication if source and isinstance(source.publication, SessionPublication) else None)
                    fresh = admission.enter_context(self._ports.authority(github, job.repository, job.target_number, retained.head_sha))
                    return fresh.allowed and fresh.head_sha == retained.head_sha and fresh.failure_identities == retained.failed_check_identities and fresh.snapshot is not None and fresh.snapshot.subject == subject

                def started(model: str) -> None:
                    record_confirmed_editing_invocation(EditingInvocationEvidence(job.backend_name, OPENSANDBOX_PROVIDER, model, "local-ci-repair"))

                try:
                    with observe_local_llm_call(backend=job.backend_name, backend_type=OPENSANDBOX_PROVIDER, provider="codex", model=None, invocation_id=job.execution_incarnation, continuation=source is not None, is_noedit=False):
                        output = invoke_opensandbox_issue(execution, prepared.workspace, prompt, repair=source, fresh_pr_branch=retained.head_ref if fresh_sandbox and not source else "", authorize_repair=authorize_repair, on_started=started if fresh_sandbox else None).output
                        if fresh_sandbox and not observed_invocations():
                            raise RuntimeError("OpenSandbox PR resubmission lacks verified provider start evidence")
                except OpenSandboxStartRefused as exc:
                    return self._capture_outcome(claim, prepared, LocalCIRepairResult(failure_reason=str(exc)), str(exc), native_pr_origin=job.job_id, pending_pause_digest=exc.pending_pause_digest)
                result = LocalCIRepairResult(attempt_started=True, no_change=output == CI_NO_CHANGE, cannot_fix=output.strip() == "CANNOT_FIX")
                native_pr_origin = (source.publication.job if source else job.job_id) if fresh_sandbox else ""
                return self._capture_outcome(claim, prepared, result, output, native_pr_origin=native_pr_origin)
            assert correction is not None
            diagnostic_text, failed_tests = correction.diagnostics, correction.failed_tests
            if correction.cloud_metadata is not None:
                subject = ObservationSubject("https://api.github.com", job.repository, job.target_number, tested_head)
                diagnostics = collect_ci_repair_diagnostics(github, subject, retained.failed_check_identities, correction.cloud_metadata, authority)
                if diagnostics.current is not None and not diagnostics.current():
                    diagnostics = CIRepairDiagnostics()
                diagnostic_text = diagnostics.render(subject.head_sha, retained.failed_check_identities)
                failed_tests = diagnostics.failed_tests()
            if not checkpoint():
                raise LocalJobProviderEntryRefused("provider-entry checkpoint failed")
            observed_job = self._store.get(job.job_id)
            if observed_job is None or observed_job.execution_incarnation != job.execution_incarnation or observed_job.runner_owner != job.runner_owner:
                raise RuntimeError("CI repair job changed before execution")

            def recheck(current: LocalJobRecord) -> bool:
                if cloud_ci:
                    # The native claim checks local publication ownership and thread history.
                    return current == observed_job and self._store.get_pr_repair_claim(current.job_id) == retained and (controller_authority is None or controller_authority())
                live = github.get_pull_request_metadata_strict(current.repository, current.target_number)  # type: ignore[attr-defined]
                return live == metadata and self._ports.local_route(current, live)

            with bind_muse_job_observation(self._store, observed_job, job.runner_owner, authorize_entry=recheck), correction.execution_context():
                result = execute_correction_without_publication(
                    correction.request,
                    diagnostic_text,
                    failed_tests,
                    correction.ports,
                    correction.extract_failed_tests,
                )

        return self._capture_outcome(claim, prepared, result, json.dumps(asdict(result), sort_keys=True, default=str))

    def _capture_outcome(self, claim: LocalJobClaim, prepared: PreparedPRRepairWorkspace, result: LocalCIRepairResult, output: str, *, native_pr_origin: str = "", pending_pause_digest: str = "") -> LocalJobExecutionResult:
        manifest = self._workspace.capture_result(claim, prepared, InvocationOutcome.COMPLETED, output, editing_invocations=observed_invocations())
        if result.failure_reason or (result.no_change and manifest.changed_files):
            outcome = InvocationOutcome.FAILED
        elif result.no_change:
            outcome = InvocationOutcome.NO_CHANGE
        elif not result.cannot_fix and result.attempt_started and manifest.changed_files:
            outcome = InvocationOutcome.COMPLETED
        else:
            outcome = InvocationOutcome.CANNOT_FIX
        diagnostic = "publication pending" if outcome is InvocationOutcome.COMPLETED else "no publishable correction"
        if outcome is InvocationOutcome.FAILED and native_pr_origin:
            diagnostic = result.failure_reason or "NO_CHANGE contradicted by tentative edits"
        if outcome is not InvocationOutcome.COMPLETED:
            manifest = replace(manifest, native_pr_origin=native_pr_origin, pending_pause_digest=pending_pause_digest)
        return LocalJobExecutionResult(outcome, replace(manifest, outcome=outcome.value).to_json(), diagnostic)


def build_local_ci_repair_job_adapter(
    store: LocalJobStore,
    ports: LocalCIRepairJobPorts,
    *,
    workspace_root: Path | None = None,
) -> LocalCIRepairJobAdapter:
    """Compose the production adapter with the durable workspace producer."""
    return LocalCIRepairJobAdapter(store, PRRepairWorkspaceProducer(store, workspace_root), ports)
