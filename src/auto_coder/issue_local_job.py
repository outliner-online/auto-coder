"""Production adapter for worker-independent local Issue implementations."""

from __future__ import annotations

import time
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol

from .attempt_manager import get_current_attempt
from .execution_trace import Outcome, get_trace_collector
from .implementation_slots import ImplementationOwner, ImplementationSlotRepository
from .issue_destination import implementation_branch
from .issue_dispatch import DispatchResult, IssueAttemptIdentity, IssueDispatchGuard
from .issue_job_workspace import IssueJobCannotFix, IssueJobSource, IssueJobWorkspaceError, IssueJobWorkspaceProducer
from .local_issue_start_notification import LocalIssueStartNotifier
from .local_job_handoff import InvocationOutcome, LocalJobClaim, LocalJobContinuation, LocalJobRecord, LocalJobStore
from .local_job_runner import LocalJobExecutionResult, LocalJobProviderEntryRefused
from .local_llm_observability import bind_local_llm_start_callback, observe_local_llm_call, reset_local_llm_start_callback
from .muse_background_observation import bind_muse_job_observation
from .opensandbox_issue import OPENSANDBOX_PROVIDER, OpenSandboxResult, invoke_opensandbox_issue, require_job_route
from .prompt_loader import render_prompt
from .specification_repository import SpecificationPairStore, specification_pair_identity
from .utils import bind_command_execution_cwd, reset_command_execution_cwd


class IssueJobGitHubPort(Protocol):
    """GitHub operations needed before a local provider may be entered."""

    def get_branch_tip_sha_strict(self, repo_name: str, branch: str) -> str: ...

    def get_issue_dispatch_snapshot_strict(self, repository: str, number: int) -> Mapping[str, object]: ...

    def add_comment_to_issue(self, repository: str, issue_number: int, body: str) -> None: ...

    def get_issue_comments_strict(self, repository: str, issue_number: int) -> list[dict[str, object]]: ...


@dataclass(frozen=True)
class IssueJobAuthorizationPorts:
    """Narrow controller policy used by the durable Issue adapter."""

    github: IssueJobGitHubPort
    main_branch: str
    author_allowed: Callable[[Any], bool]
    authorize_dispatch: Callable[[str, int, Any], Optional[Any]]
    implementation_generation: Callable[[str, Any, Any], str]
    retained_generation: Callable[[str, int, Any], str] | None = None


def issue_job_authorization_ports(controller: object) -> IssueJobAuthorizationPorts:
    """Project a controller-shaped object onto the adapter's explicit ports."""
    config = getattr(controller, "config")
    return IssueJobAuthorizationPorts(
        github=getattr(controller, "github"),
        main_branch=getattr(config, "MAIN_BRANCH"),
        author_allowed=getattr(controller, "_is_issue_author_allowed"),
        authorize_dispatch=getattr(controller, "_authorize_issue_dispatch"),
        implementation_generation=getattr(controller, "_compute_implementation_generation"),
        retained_generation=getattr(controller, "_retained_issue_generation", None),
    )


class IssueLocalJobAdapter:
    """Revalidate an accepted Issue attempt and execute it in its private clone."""

    def __init__(
        self,
        ports: IssueJobAuthorizationPorts,
        repository: str,
        store: LocalJobStore,
        slots: ImplementationSlotRepository,
        repository_path: Path,
    ) -> None:
        self._ports = ports
        self._repository = repository
        self._store = store
        self._slots = slots
        self._repository_path = repository_path.resolve()
        self._start_notifier = LocalIssueStartNotifier(store, ports.github)

    def recover_start_notifications(self, repository: str, job_ids: frozenset[str] | None) -> None:
        """Recover notification effects independently of invocation settlement."""
        self._start_notifier.recover(repository, job_ids)

    def authorize_provider_entry(self, job: LocalJobRecord) -> bool:
        return self._authorize_job(job, for_start=True)

    @staticmethod
    def _dispatch_authority(job: LocalJobRecord) -> DispatchResult | None:
        repository_owner, repository_name = job.repository.split("/", 1)
        identity = IssueAttemptIdentity(repository_owner, repository_name, job.target_number, job.upstream_attempt)
        authority = IssueDispatchGuard().inspect_local_job_authority(identity)
        if authority is None or authority.claim_incarnation != job.upstream_incarnation:
            return None
        return authority

    def _authorize_job(self, job: LocalJobRecord, *, for_start: bool) -> bool:
        if job.opensandbox_route:
            require_job_route(job)
        if job.repository != self._repository:
            return False
        if not job.implementation_target_branch:
            return False
        try:
            specification_pair = SpecificationPairStore().read(
                job.repository,
                job.target_number,
                job.upstream_attempt,
            )
        except ValueError as exc:
            raise RuntimeError(f"recorded specification repository pair conflicts with active work: {exc}") from exc
        if specification_pair is None:
            raise RuntimeError(f"recorded specification repository pair is missing for " f"{job.repository}#{job.target_number}; provider entry is deferred")
        if not job.specification_pair_identity or specification_pair_identity(specification_pair) != job.specification_pair_identity:
            raise RuntimeError("recorded specification repository pair conflicts with the exact pair admitted for the durable job; provider entry is deferred")
        destination = implementation_branch(specification_pair.implementation, job.target_number, known_explicit=job.explicit_destination)
        if specification_pair.implementation.canonical_name.casefold() != job.repository.casefold() or destination != job.implementation_target_branch:
            raise RuntimeError("recorded specification repository pair conflicts with the " "durable implementation target; provider entry is deferred")
        # Ordinary attempts use the numeric attempt projection. Explicit retry
        # attempts use their own opaque durable authority and are fenced by the
        # dispatch incarnation below rather than the unrelated numeric counter.
        if job.upstream_attempt.isdigit() and str(get_current_attempt(job.repository, job.target_number)) != job.upstream_attempt:
            return False
        authority = self._dispatch_authority(job)
        if authority is None:
            return False
        owner = ImplementationOwner("issue", job.target_number)
        if not job.implementation_execution_id or job.implementation_execution_id not in self._slots.active_execution_ids(owner):
            return False
        if job.cloud_predecessor:
            from .cloud_issue_followup import check_attempt

            old = self._store.get(job.cloud_predecessor)
            if not old or (old.repository, old.target_number) != (job.repository, job.target_number):
                return False
            if job.provider_entered:
                check_attempt(self._ports.github, old)
            if authority.admitted or authority.provider != "codex-exec-cloud" or authority.backend_name != job.backend_name or not self._slots.matches_retained_issue(old, job):
                return False
        try:
            from .managed_implementation_handoff import current_job_contract

            current_job_contract(self._ports.github, job)
            snapshot = self._ports.github.get_issue_dispatch_snapshot_strict(job.repository, job.target_number)
            if not isinstance(snapshot, Mapping) or not self._ports.author_allowed(snapshot):
                return False
            if not for_start and self._ports.retained_generation is not None:
                current_generation = self._ports.retained_generation(job.repository, job.target_number, snapshot)
            else:
                authorized = self._ports.authorize_dispatch(job.repository, job.target_number, snapshot)
                if authorized is None:
                    return False
                current_generation = self._ports.implementation_generation(job.repository, authorized, None)
            if self._slots.implementation_generation(owner) != current_generation:
                return False
        except Exception:
            return False
        if job.workspace_path:
            IssueJobWorkspaceProducer.require_live_target(job)
        return True

    @staticmethod
    def _workspace_prompt(job: LocalJobRecord) -> str:
        """Derive Git context from the job-owned fetch, including on resume."""
        if not job.explicit_destination:
            return job.invocation_input
        if not job.source_ref or not job.source_commit:
            raise LocalJobProviderEntryRefused("The targeted Issue job has no pinned source")
        return render_prompt(
            "issue.local_implementation_workspace",
            include_header=False,
            task_prompt=job.invocation_input,
            source_ref=job.source_ref,
            source_commit=job.source_commit,
            target_branch=job.implementation_target_branch,
            work_branch=job.work_branch,
        )

    def authorize_recovery(self, job: LocalJobRecord) -> bool:
        """Revalidate the same accepted attempt without fresh admission."""
        if self._ports.retained_generation is None:
            return self.authorize_provider_entry(job)
        return job.provider_entered and self._authorize_job(job, for_start=False)

    def recover_continuation(
        self,
        job: LocalJobRecord,
        provider_session: str,
        remaining_seconds: float,
    ) -> LocalJobExecutionResult | None:
        """Promote only an exact output already confirmed by Muse settlement."""
        del provider_session, remaining_seconds
        continuation = self._store.get_continuation(job.job_id)
        if continuation is None or not continuation.final_output:
            return None
        checkpoint = IssueJobWorkspaceProducer(
            self._store,
            implementation_slots=self._slots,
        ).recover_confirmed_output(LocalJobClaim(job, True), continuation.final_output)
        return LocalJobExecutionResult(InvocationOutcome.COMPLETED, checkpoint.result_reference)

    def invoke(self, job: LocalJobRecord) -> LocalJobExecutionResult:
        return self.invoke_at_provider_entry(job, lambda: self._store.mark_provider_entered(LocalJobClaim(job, True)))

    def recover_resume_result(self, job: LocalJobRecord) -> LocalJobExecutionResult | None:
        """Recover settled provider edits that may not yet have reached handoff."""
        from .worktree_utils import bind_existing_local_workspace, sync_worktree_changes_back

        continuation = self._store.get_continuation(job.job_id)
        if continuation is None or not continuation.final_output:
            return None
        self.validate_resume(job, continuation)
        with bind_existing_local_workspace(Path(continuation.provider_workspace), Path(job.workspace_path)) as binding:
            sync_worktree_changes_back(binding.workspace, binding.caller_root, binding)
        if continuation.final_output.strip() == "CANNOT_FIX":
            return LocalJobExecutionResult(InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")
        return self.recover_continuation(job, continuation.provider_session, 0.0)

    def recover_pending_result(self, job: LocalJobRecord) -> LocalJobExecutionResult | None:
        """Recover a settled candidate held only by proven predecessor task history."""
        from .muse_retained_result import confirm_muse_retained_result

        continuation = self._store.get_continuation(job.job_id)
        if continuation is None or (not continuation.candidate_output and not self._store.get_continuation_observation(job.job_id)):
            return None
        self.validate_resume(job, continuation)
        if not confirm_muse_retained_result(self._store, job):
            return None
        return self.recover_resume_result(job)

    def validate_resume(self, job: LocalJobRecord, continuation: LocalJobContinuation) -> None:
        """Refuse reuse until both the controller and every old writer are gone."""
        from .llm_backend_config import get_llm_config
        from .local_job_runner import runner_owner_alive, writer_group_settled

        if get_llm_config(repo_name=job.repository).resolve_backend_type(job.backend_name) != "muse":
            raise RuntimeError("Explicit session resumption currently supports Muse only")
        if continuation.execution_incarnation != job.execution_incarnation or not continuation.provider_workspace or not continuation.writer_owner:
            raise RuntimeError("Retained session lacks its provider workspace or writer identity")
        if runner_owner_alive(continuation.writer_owner) is not False:
            raise RuntimeError("Previous Muse host is live or its liveness is unknown")
        if not writer_group_settled(continuation.writer_owner):
            raise RuntimeError("Previous Muse process group still has live or unverified writers")
        workspace = Path(continuation.provider_workspace)
        producer = IssueJobWorkspaceProducer(self._store)
        if not workspace.is_dir() or not Path(job.workspace_path).is_dir():
            raise RuntimeError("Retained workspace is unavailable")
        if producer._git(workspace, "rev-parse", "HEAD") != job.source_commit or producer._git(Path(job.workspace_path), "rev-parse", "HEAD") != job.source_commit:
            raise RuntimeError("Retained workspace HEAD no longer matches the accepted source")

    def resume_continuation(self, job: LocalJobRecord, provider_session: str, executor_token: str) -> LocalJobExecutionResult:
        """Submit a follow-up in the original Muse root and checkpoint its handoff."""
        from .local_execution_boundary import bind_local_execution_boundary
        from .muse_client import MuseClient
        from .worktree_utils import bind_existing_local_workspace, sync_worktree_changes_back

        continuation = self._store.get_continuation(job.job_id)
        if continuation is None or continuation.executor_token != executor_token or continuation.provider_session != provider_session:
            raise RuntimeError("Retained session binding changed before resume")
        client = MuseClient(backend_name=job.backend_name)
        if not self._store.bind_continuation_writer(job.job_id, executor_token, Path(continuation.provider_workspace), continuation.writer_owner, deadline_at=time.time() + client.timeout):
            raise RuntimeError("Explicit continuation budget could not be retained")
        prompt = render_prompt("issue.local_resume", task_prompt=self._workspace_prompt(job))
        with bind_existing_local_workspace(Path(continuation.provider_workspace), Path(job.workspace_path)) as binding:
            with bind_local_execution_boundary(binding, backend_type="muse", editable=True) as boundary:
                if not self.authorize_provider_entry(job):
                    raise RuntimeError("Retained authority changed before Muse continuation")
                with bind_muse_job_observation(self._store, job, executor_token):
                    output = client.continue_session(provider_session, prompt)
                boundary.record_backend_success(binding.invocation_id)
                if not boundary.evidence().handoff_authorized:
                    raise RuntimeError("Resumed Muse writers did not settle")
                sync_worktree_changes_back(binding.workspace, binding.caller_root, binding)
        if output.strip() == "CANNOT_FIX":
            return LocalJobExecutionResult(InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")
        checkpoint = IssueJobWorkspaceProducer(self._store, implementation_slots=self._slots).recover_confirmed_output(LocalJobClaim(job, True), output)
        return LocalJobExecutionResult(InvocationOutcome.COMPLETED, checkpoint.result_reference)

    def invoke_at_provider_entry(
        self,
        job: LocalJobRecord,
        mark_provider_entered: Callable[[], bool],
    ) -> LocalJobExecutionResult:
        from . import cli_helpers
        from .llm_backend_config import BACKEND_DEFINITIONS, LLMBackendConfiguration, active_repo_context, get_llm_config

        # LocalJobRunner already owns this exact incarnation; the workspace
        # producer only needs the fenced identity for its durable writes.
        claim = LocalJobClaim(job, True)
        source = IssueJobSource(
            job.repository,
            self._repository_path,
            job.implementation_target_branch,
            f"issue-{job.target_number}-attempt-{job.upstream_attempt}",
        )
        producer = IssueJobWorkspaceProducer(self._store, implementation_slots=self._slots)
        entered = False
        cloud_config: LLMBackendConfiguration | None = None

        def checked_factory_config(required_provider: str) -> LLMBackendConfiguration:
            config = get_llm_config(repo_name=job.repository)
            if cli_helpers.backend_factory_type(config, job.backend_name) != required_provider:
                raise LocalJobProviderEntryRefused(f"Backend '{job.backend_name}' no longer resolves to {required_provider}")
            return config

        def run(workspace: Path, prompt: str) -> str | OpenSandboxResult:
            nonlocal entered

            observed_job = self._store.get(job.job_id)
            if not observed_job or observed_job.execution_incarnation != job.execution_incarnation or observed_job.invocation_input != prompt:
                raise LocalJobProviderEntryRefused("Job authority changed after workspace preparation")
            try:
                authorized = self.authorize_provider_entry(observed_job)
            except (OSError, RuntimeError, ValueError) as exc:
                raise LocalJobProviderEntryRefused(f"Cannot revalidate the prepared Issue workspace: {exc}") from exc
            if not authorized:
                raise LocalJobProviderEntryRefused("authoritative provider-entry permission denied after preparation")
            prompt = self._workspace_prompt(observed_job)
            factory_config = cloud_config
            if factory_config is None and provider != OPENSANDBOX_PROVIDER and provider in BACKEND_DEFINITIONS:
                factory_config = checked_factory_config(provider)
            if not mark_provider_entered():
                raise LocalJobProviderEntryRefused("provider-entry checkpoint failed")
            entered = True
            # Only the entry flag may have changed since workspace authorization.
            # Bind the durable post-checkpoint record for Cloud delivery checks.
            entered_job = self._store.get(job.job_id)
            if entered_job is None or entered_job != replace(observed_job, provider_entered=True):
                raise RuntimeError("Issue job authority changed during provider entry")
            authority = self._dispatch_authority(entered_job)
            if authority != observed_authority or authority is None:
                raise RuntimeError("Issue job lost its admitted provider")
            notification_token = bind_local_llm_start_callback(lambda start: self._start_notifier.observe_and_publish(entered_job, backend=start.backend, model=start.model, cloud_thread=start.cloud_thread))
            try:
                if authority.provider == OPENSANDBOX_PROVIDER:

                    def authorize_issue() -> bool:
                        if not self.authorize_provider_entry(entered_job):
                            return False
                        tip = self._ports.github.get_branch_tip_sha_strict(job.repository, entered_job.implementation_target_branch)
                        return tip == entered_job.source_commit and self._store.get(job.job_id) == entered_job and self._dispatch_authority(entered_job) == authority

                    trace = get_trace_collector().start_execution(job.repository, "issue", job.target_number, origin="local-backend", stage_id="issue.opensandbox", label="OpenSandbox Issue execution", facts={"job_id": job.job_id, "source_commit": entered_job.source_commit})
                    with trace, ExitStack() as observation:

                        def started(model: str) -> None:
                            observation.enter_context(observe_local_llm_call(backend=job.backend_name, backend_type=OPENSANDBOX_PROVIDER, provider="codex", model=model, invocation_id=job.execution_incarnation, continuation=False, is_noedit=False))

                        output = invoke_opensandbox_issue(entered_job, workspace, prompt, authorize_issue=authorize_issue, on_started=started)
                        trace.set_outcome(Outcome.COMPLETED)
                        return output
                model_config = factory_config if factory_config is not None else get_llm_config(repo_name=job.repository)
                model = model_config.get_model_for_backend(job.backend_name) or ""
                manager = cli_helpers.build_backend_manager(selected_backends=[job.backend_name], primary_backend=job.backend_name, models={job.backend_name: model}, config=factory_config)
                # Independent runner threads use separate private roots.
                token = bind_command_execution_cwd(str(workspace))
                try:
                    if job.cloud_predecessor and manager.get_current_backend_identity()[:2] != (job.backend_name, "codex-exec-cloud"):
                        raise RuntimeError("Refusing a different Cloud follow-up backend")
                    with bind_muse_job_observation(self._store, entered_job, entered_job.runner_owner, authorize_entry=self.authorize_provider_entry):
                        return manager._run_llm_cli(prompt)
                finally:
                    reset_command_execution_cwd(token)
            finally:
                reset_local_llm_start_callback(notification_token)

        # The runner thread does not inherit the dispatcher's repository context.
        # Keep the manager and client on the same repository as the selected alias.
        try:
            with active_repo_context(job.repository):
                observed_authority = self._dispatch_authority(job)
                if observed_authority is None:
                    raise LocalJobProviderEntryRefused("Issue job lost its admitted provider")
                provider = observed_authority.provider
                if provider == OPENSANDBOX_PROVIDER:
                    if observed_authority.admitted or observed_authority.backend_name != job.backend_name or observed_authority.provider_reference not in {"", job.job_id}:
                        raise LocalJobProviderEntryRefused("OpenSandbox job lost its durable provider handoff")
                    require_job_route(job)
                if provider == "codex-exec-cloud":
                    cloud_config = checked_factory_config(provider)
                checkpoint = producer.execute(claim, source, run, checkpoint_result=False)
        except IssueJobCannotFix:
            return LocalJobExecutionResult(InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")
        except IssueJobWorkspaceError as exc:
            if job.explicit_destination and not entered:
                raise LocalJobProviderEntryRefused(f"Cannot prepare the bound Issue destination: {exc}") from exc
            raise
        return LocalJobExecutionResult(InvocationOutcome.COMPLETED, checkpoint.result_reference)
