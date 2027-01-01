"""Bounded provider-adapter composition for ordinary Issue dispatch."""

import os
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, List, Mapping, Optional

from .automation_config import AutomationConfig
from .implementation_slots import ImplementationSlotRepository
from .issue_destination import IssueDestination, Selection
from .issue_dispatch import AdapterOutcome, CandidateHandoff, DispatchOutcome, DispatchResult, IssueAttemptIdentity, IssueDispatchGuard
from .issue_stage_routing import ImplementationRetryRequest
from .label_manager import LabelManagerContext
from .llm_backend_config import BACKEND_DEFINITIONS, OPENSANDBOX_PROVIDER, TASK_ONLY_BACKEND_TYPES, BackendExecution
from .util.gh_cache import GitHubClient

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobStore
    from .specification_repository import ResolvedSpecificationPair


@dataclass(frozen=True)
class IssueDispatchExecution:
    """Structured ordinary-dispatch result plus its presentation actions."""

    result: DispatchResult
    actions: List[str]


@dataclass(frozen=True)
class OrdinaryIssueAdapterEffects:
    """Narrow ports to the provider-specific effect owners."""

    process_codex_cloud: Callable[..., List[str]]
    process_claude_routine: Callable[..., List[str]]
    take_local_actions: Callable[..., List[str]]
    record_dispatch_stage: Callable[..., None]


@dataclass(frozen=True)
class OrdinaryIssueAdapterInput:
    """The bounded inputs needed to compose existing ordinary provider adapters."""

    repo_name: str
    issue_data: Mapping[str, Any]
    config: AutomationConfig
    github_client: GitHubClient
    candidate_names: List[str]
    identity: IssueAttemptIdentity
    numeric_attempt: int
    effects: OrdinaryIssueAdapterEffects
    authorize_new_attempt: bool = False
    label_context: Optional[LabelManagerContext] = None
    implementation_slots: Optional[ImplementationSlotRepository] = None
    retry_authority: Optional[ImplementationRetryRequest] = None
    local_job_store: Optional["LocalJobStore"] = None
    implementation_execution_id: str = ""
    specification_pair: Optional["ResolvedSpecificationPair"] = None
    require_supervised: bool = False
    difficult_operator_retry: bool = False
    high_score_pool: bool = False


class OrdinaryIssueAdapterComposition:
    """Resolve candidates and invoke the existing provider effect owners."""

    LOCAL_JOB_PROVIDERS = BACKEND_DEFINITIONS.keys() - TASK_ONLY_BACKEND_TYPES

    def __init__(self, dispatch_guard: Optional[IssueDispatchGuard] = None) -> None:
        self._dispatch_guard = dispatch_guard or IssueDispatchGuard()

    @staticmethod
    def _targeted_dispatch(request: OrdinaryIssueAdapterInput, destination: IssueDestination) -> IssueDispatchExecution:
        """Do not pass an Issue target to a route without its own destination guard."""
        reason = f"Deferred issue #{request.identity.issue_number}: implementation route cannot yet verify Target-Branch {destination.branch}"
        return IssueDispatchExecution(DispatchResult(request.identity, DispatchOutcome.DEFERRED, diagnostic=reason), [reason])

    def dispatch(self, request: OrdinaryIssueAdapterInput) -> IssueDispatchExecution:
        from .cli_helpers import build_backend_manager
        from .cloud_issue_destination import CloudDestinationConflict, require_cloud_evidence, require_cloud_history
        from .cloud_manager import CloudManager
        from .cloud_run import CloudRunRepository
        from .exceptions import AutoCoderUsageLimitError, CloudSubmissionNotStartedError
        from .execution_trace import EventKind, Outcome
        from .issue_provider_deferral import IssueAccountingDeferred, IssueProviderNotStarted, IssuePublicationBlocked
        from .llm_backend_config import get_llm_config
        from .managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts, is_operator_dispatch, owns_supervised_retry
        from .managed_implementation_handoff import implementation_prompt
        from .retry_dispatch import RetryDispatchRepository
        from .worktree_utils import LocalPreparationNotStartedError

        issue_number = request.identity.issue_number
        pair = request.specification_pair
        try:
            contracts = ManagedImplementationContracts(request.github_client, dispatch_guard=self._dispatch_guard)
            baseline = contracts.admitted_baseline(request.repo_name, issue_number)
            if pair != baseline.pair:
                raise ManagedContractUnavailable("Recorded specification pair does not match the adopted product and specification repositories")
            previous = self._dispatch_guard.bound_destination(request.identity)
            require_cloud_history(request.repo_name, issue_number, previous)
            retained = self._dispatch_guard.inspect(request.identity, import_legacy=not request.authorize_new_attempt)
            if retained is not None:
                contracts.work.pin_implementation_attempt(baseline, request.identity.implementation_attempt_id, retained.claim_incarnation, require_existing=True)
        except Exception as exc:
            reason = f"Deferred issue #{issue_number}: adopted implementation contract unavailable: {exc}"
            return IssueDispatchExecution(DispatchResult(request.identity, DispatchOutcome.DEFERRED, diagnostic=reason), [reason])
        implementation_branch = baseline.pair.implementation.target_branch
        destination = None
        # Existing effects retain their original owner. A released read deferral
        # can lead to a new effect, so it still needs destination admission.
        if request.candidate_names and (retained is None or retained.read_deferral is not None):
            from .local_job_handoff import LocalJobStore

            # A missing binding cannot turn an explicitly targeted retry into
            # a first admission, even after the Issue body has been edited.
            try:
                jobs = request.local_job_store or LocalJobStore()
                jobs.check_issue_destination(request.repo_name, issue_number, previous)
            except Exception as exc:
                diagnostic = f"Deferred issue #{issue_number}: cannot verify the retained Issue destination ({exc})"
                return IssueDispatchExecution(DispatchResult(request.identity, DispatchOutcome.DEFERRED, diagnostic=diagnostic), [diagnostic])

            def prior_work() -> bool:
                if contracts.work.retained_implementation_work(request.repo_name, issue_number):
                    return True
                return bool(jobs.issue_job_evidence(request.repo_name, issue_number))

            destination = self._dispatch_guard.resolve_destination(request.identity, request.issue_data.get("body") or "", implementation_branch, request.github_client, prior_work)
            if destination.state != Selection.SELECTED or (not destination.explicit and destination.branch != implementation_branch):
                reason = destination.diagnostic or f"Recorded Issue destination {destination.branch} differs from the admitted implementation branch"
                diagnostic = f"Deferred issue #{issue_number}: {reason}"
                return IssueDispatchExecution(DispatchResult(request.identity, DispatchOutcome.DEFERRED, diagnostic=diagnostic), [diagnostic])
            implementation_branch = destination.branch
        candidates: List[CandidateHandoff] = []
        followup = request.config.cloud_followup
        retry = request.retry_authority
        llm_config = get_llm_config(repo_name=request.repo_name)
        names = request.candidate_names
        if request.retry_authority and request.retry_authority.request_id.startswith("cloud-followup-") and not followup:
            raise ValueError("Refusing ordinary replay of Cloud follow-up authority")
        if followup:
            if not request.local_job_store or not request.retry_authority or request.retry_authority.request_id != followup.request_id or request.retry_authority.ownership_reference != request.implementation_execution_id:
                raise ValueError("Missing Cloud follow-up retry ownership")
            old = followup.stopped(request.local_job_store, request.repo_name, issue_number)
            if old.owner_generation != request.retry_authority.generation or old.adopted_specification_id != baseline.adoption_id or old.backend_name not in names or llm_config.resolve_backend_type(old.backend_name) != "codex-exec-cloud":
                raise ValueError("Cloud follow-up contract or backend has changed")
            names = [old.backend_name]
        supervised = request.require_supervised or is_operator_dispatch(retry)
        for name in names:
            backend_config = llm_config.get_backend_config(name)
            provider = (backend_config.backend_type if backend_config is not None else None) or name
            if backend_config and backend_config.enabled and provider.lower() not in BACKEND_DEFINITIONS:
                # Keep the existing NOT_STARTED fallback for unsupported
                # types in legacy pools.
                with suppress(ValueError):
                    if llm_config.resolve_backend_type(name) == OPENSANDBOX_PROVIDER:
                        provider = OPENSANDBOX_PROVIDER
            backend_type = provider.lower()
            if request.difficult_operator_retry and backend_type != "codex-exec-cloud":
                continue
            if os.environ.get("AUTO_CODER_DEVELOPMENT_CONTROLLER") == "1" and backend_type != OPENSANDBOX_PROVIDER:
                continue
            definition = BACKEND_DEFINITIONS.get(backend_type)
            task_only = definition is not None and definition.task_only
            transfer = request.local_job_store is not None and definition is not None and not task_only
            if definition is not None and definition.execution is BackendExecution.ISOLATED_JOB and (not transfer or not request.implementation_execution_id):
                break
            if supervised and not task_only:
                # Both automatic successors and operator jobs need a live scoped lease.
                if definition is None or not transfer or not request.implementation_execution_id:
                    continue
                if not owns_supervised_retry(baseline, retry, request.implementation_slots, request.implementation_execution_id):
                    continue
                if definition.execution is BackendExecution.HOSTED:
                    if not backend_config or not backend_config.enabled or backend_config.environment_repository != request.repo_name:
                        continue
                    if backend_type == "codex-exec-cloud" and is_operator_dispatch(retry) and not backend_config.supports_cloud_exec_options():
                        continue
                    environment = backend_config.environment_id
                    if not isinstance(environment, str) or not environment or environment != environment.strip():
                        continue
            if destination and destination.explicit and not task_only and not transfer:
                # Preserve ranking. Neither this route nor unverified fallback
                # may convert a bound target into default-branch work.
                if not candidates:
                    return self._targeted_dispatch(request, destination)
                break
            candidates.append(CandidateHandoff(name, provider, transfer))

        actions: List[str] = []
        publication_reason = "implementation publication role already owned"

        # Legacy remote submission needs exclusive publication ownership up
        # front. A supervised job can execute privately before publication.
        private_fallback = bool(is_operator_dispatch(retry) and request.local_job_store and any(item.provider.lower() in self.LOCAL_JOB_PROVIDERS for item in candidates))

        def invoke(candidate: CandidateHandoff) -> AdapterOutcome:
            nonlocal actions, publication_reason
            active = self._dispatch_guard.inspect(request.identity)
            try:
                managed_contract = ManagedImplementationContracts(request.github_client, dispatch_guard=self._dispatch_guard).resolve_attempt(
                    request.repo_name,
                    issue_number,
                    request.identity.implementation_attempt_id,
                    incarnation=active.claim_incarnation if active else "",
                    expected_pair=pair,
                    expected_adoption_id=baseline.adoption_id,
                )
            except ManagedContractUnavailable as exc:
                return AdapterOutcome(DispatchOutcome.NOT_STARTED, diagnostic=f"Adopted implementation contract unavailable: {exc}")
            backend_type = candidate.provider.lower()
            definition = BACKEND_DEFINITIONS.get(backend_type)
            task_only = definition is not None and definition.task_only
            observed_acceptance: List[AdapterOutcome] = []

            def accepted_evidence(diagnostic: str = "") -> Optional[AdapterOutcome]:
                """Resolve acceptance from the candidate's exact durable evidence."""
                binding = CloudManager(request.repo_name).get_binding(issue_number)
                if backend_type == "codex-cloud":
                    match_attempt = request.numeric_attempt
                    retry_handoff = None
                    if request.retry_authority is not None:
                        retry_handoff = RetryDispatchRepository(request.repo_name).get(request.retry_authority.request_id)
                        if retry_handoff is not None and retry_handoff.numeric_attempt is not None:
                            match_attempt = retry_handoff.numeric_attempt
                    runs = CloudRunRepository(request.repo_name).list_for_issue(issue_number)
                    matching = [
                        run
                        for run in runs
                        if str(run.attempt) == str(match_attempt)
                        and run.backend_name == candidate.backend_name
                        and run.task_id
                        and run.submission_outcome == "accepted"
                        and run.adoption_id == managed_contract.adoption.adoption_id
                        and run.implementation_attempt == request.identity.implementation_attempt_id
                        and active is not None
                        and run.implementation_incarnation == active.claim_incarnation
                    ]
                    if matching:
                        run = matching[-1]
                        try:
                            require_cloud_evidence(request.repo_name, issue_number, self._dispatch_guard.bound_destination(request.identity), run=run, handoff=retry_handoff)
                        except Exception as exc:
                            return AdapterOutcome(DispatchOutcome.INDETERMINATE, diagnostic=f"Cannot confirm the Codex Cloud destination: {exc}", tracking_complete=False)
                        exact_binding = binding is not None and binding.provider == backend_type and binding.backend_name == candidate.backend_name and binding.task_id == run.task_id
                        tracking_complete = exact_binding
                        evidence_diagnostic = "" if exact_binding else "secondary tracking incomplete"
                        if retry_handoff is not None and retry_handoff.outcome in {"accepted", "completed"} and retry_handoff.external_id == run.task_id:
                            tracking_complete = retry_handoff.tracking_complete and exact_binding
                            evidence_diagnostic = retry_handoff.diagnostic or evidence_diagnostic
                        combined = "; ".join(part for part in (evidence_diagnostic, diagnostic) if part)
                        return AdapterOutcome(DispatchOutcome.REMOTE_ACCEPTED, run.task_id, combined, tracking_complete=tracking_complete)
                return None

            request.effects.record_dispatch_stage(
                issue_number,
                "issue.dispatch.selection",
                f"issue#{issue_number} dispatch candidate selected",
                Outcome.UNKNOWN,
                {
                    "candidate_pool": "cloud" if task_only else "local",
                    "backend_type": backend_type,
                    "backend_name": candidate.backend_name,
                    **(
                        {
                            "implementation_repository": pair.implementation.canonical_name,
                            "implementation_branch": implementation_branch,
                            "specification_repository": pair.specification.canonical_name,
                            "specification_branch": pair.specification.target_branch,
                        }
                        if pair is not None
                        else {}
                    ),
                },
                kind=EventKind.STAGE_STARTED,
            )
            try:
                if backend_type == "codex-cloud":
                    # Check PATH before creating a legacy retry journal or entering
                    # the provider. Never infer non-delivery from a send's output.
                    if retry and (private_fallback or retry.request_id.startswith("specification-successor-")) and RetryDispatchRepository(request.repo_name).get(retry.request_id) is None:
                        from .utils import CommandExecutor

                        probe = CommandExecutor.run_command(["codex", "cloud", "exec", "--help"], timeout=10, stream_output=False)
                        reason = ""
                        if not probe.success:
                            reason = "Legacy codex cloud exec unavailable before retry submission" if private_fallback else "Legacy codex cloud exec unavailable before successor submission"
                        elif private_fallback:
                            from .workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose

                            role = WorkflowPrBindingRepository(request.repo_name).get_active(issue_number, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=request.repo_name)
                            if role.binding:
                                reason = "Legacy submission requires exclusive publication ownership"
                        if reason:
                            request.effects.record_dispatch_stage(issue_number, "issue.dispatch.codex-cloud", f"issue#{issue_number} {reason}", Outcome.SKIPPED, {"backend_name": candidate.backend_name, "reason": reason})
                            return AdapterOutcome(DispatchOutcome.NOT_STARTED, diagnostic=reason)
                    actions = request.effects.process_codex_cloud(
                        request.repo_name,
                        request.issue_data,
                        request.config,
                        request.github_client,
                        ordinary_dispatch=True,
                        **({"destination": destination} if destination and destination.explicit else {}),
                        backend_name=candidate.backend_name,
                        label_context=request.label_context,
                        **({"specification_pair": pair} if pair is not None else {}),
                        managed_contract=managed_contract,
                        implementation_attempt=request.identity.implementation_attempt_id,
                        implementation_incarnation=active.claim_incarnation if active else "",
                        **({"implementation_slots": request.implementation_slots} if request.implementation_slots is not None else {}),  # type: ignore[arg-type]
                        **({"retry_authority": request.retry_authority} if request.retry_authority is not None else {}),  # type: ignore[arg-type]
                    )
                elif backend_type == "claude-routine":
                    actions = request.effects.process_claude_routine(
                        request.repo_name,
                        request.issue_data,
                        request.config,
                        request.github_client,
                        **({"destination": destination} if destination and destination.explicit else {}),
                        backend_name=candidate.backend_name,
                        label_context=request.label_context,
                        acceptance_observer=observed_acceptance.append,
                        **({"specification_pair": pair} if pair is not None else {}),
                        managed_contract=managed_contract,
                        implementation_attempt=request.identity.implementation_attempt_id,
                        implementation_incarnation=active.claim_incarnation if active else "",
                        **({"retry_authority": request.retry_authority} if request.retry_authority is not None else {}),  # type: ignore[arg-type]
                    )
                elif definition is not None and not task_only:
                    from .opensandbox_issue import OpenSandboxIssueError, broker_issue_scope

                    reason = route = ""
                    if definition.execution is BackendExecution.ISOLATED_JOB:
                        if request.high_score_pool:
                            backend = llm_config.get_backend_config(candidate.backend_name)
                            if backend is None or not backend.enabled or candidate.backend_name not in llm_config.get_high_score_cloud_candidates():
                                reason = "OpenSandbox alias is no longer selected by the high-score backend pool"
                        elif not any(candidate.backend_name in group for group in llm_config.get_ordinary_priority_groups()):
                            reason = "OpenSandbox alias is no longer selected by the ordinary backend pool"
                        if not reason:
                            try:
                                scope, route = broker_issue_scope(request.repo_name, issue_number)
                                if scope is None:
                                    reason = "OpenSandbox broker scope unavailable"
                                    actions = [reason]
                                    return AdapterOutcome(DispatchOutcome.NOT_STARTED, diagnostic=reason, stop_after_release=True)
                                if not scope.eligible:
                                    reason = "OpenSandbox broker scope excludes this Issue"
                            except OpenSandboxIssueError as exc:
                                reason = str(exc)
                    if reason:
                        actions = [reason]
                        request.effects.record_dispatch_stage(
                            issue_number,
                            "issue.dispatch.opensandbox-scope",
                            f"issue#{issue_number} OpenSandbox broker scope",
                            Outcome.SKIPPED,
                            {"backend_name": candidate.backend_name, "backend_type": backend_type, "reason": reason, "provider_started": False},
                        )
                        return AdapterOutcome(DispatchOutcome.NOT_STARTED, diagnostic=reason)
                    manager = None
                    if definition.factory is not None:
                        model = llm_config.get_model_for_backend(candidate.backend_name) or ""
                        build_manager = partial(build_backend_manager, required_provider="codex-exec-cloud") if request.difficult_operator_retry else build_backend_manager
                        manager = build_manager(
                            selected_backends=[candidate.backend_name],
                            primary_backend=candidate.backend_name,
                            models={candidate.backend_name: model},
                        )
                    if request.local_job_store is not None:
                        from .local_job_handoff import LocalJobKind, LocalJobOffer
                        from .specification_repository import specification_pair_identity

                        prompt = implementation_prompt(managed_contract, destination=destination)
                        if followup:
                            prompt = followup.render(prompt)
                        if supervised and not owns_supervised_retry(managed_contract.adoption, retry, request.implementation_slots, request.implementation_execution_id):
                            return AdapterOutcome(DispatchOutcome.DEFERRED, diagnostic="Replacement execution lost retry ownership before handoff")
                        accepted = request.local_job_store.offer_issue(
                            LocalJobOffer(
                                LocalJobKind.ISSUE_IMPLEMENTATION,
                                request.repo_name,
                                issue_number,
                                request.identity.implementation_attempt_id,
                                candidate.backend_name,
                                prompt,
                                request.implementation_execution_id,
                                pair.specification.canonical_name if pair is not None else str(request.issue_data.get("specification_repository", "")),
                                pair.specification.target_branch if pair is not None else str(request.issue_data.get("specification_branch", "")),
                                implementation_branch,
                                specification_pair_identity(pair),
                                managed_contract.adoption.adoption_id,
                                cloud_predecessor=followup.job_id if followup else "",
                                cloud_hosted_check=followup.hosted_check if followup and followup.hosted_check else "",
                                explicit_destination=bool(destination and destination.explicit),
                                opensandbox_route=route,
                            ),
                            request.identity,
                            self._dispatch_guard,
                        )
                        if accepted is None:
                            return AdapterOutcome(DispatchOutcome.INDETERMINATE, diagnostic="durable local-job handoff was not confirmed", tracking_complete=False)
                        actions = [f"Accepted local implementation job {accepted.job_id} for issue #{issue_number}"]
                        if request.label_context is not None:
                            request.label_context.keep_label()
                        request.effects.record_dispatch_stage(
                            issue_number,
                            "issue.dispatch.local-job",
                            f"issue#{issue_number} local implementation handoff",
                            Outcome.ACCEPTED_HANDOFF,
                            {"backend_name": candidate.backend_name, "backend_type": backend_type, "job_id": accepted.job_id, "state": accepted.state.value, **({"cloud_predecessor": accepted.cloud_predecessor, "hosted_check_pending": bool(accepted.cloud_hosted_check)} if followup else {})},
                        )
                        return AdapterOutcome(DispatchOutcome.LOCAL_ACCEPTED, accepted.job_id)
                    assert manager is not None
                    actions = request.effects.take_local_actions(
                        request.repo_name,
                        request.issue_data,
                        request.config,
                        request.github_client,
                        backend_manager=manager,
                        implementation_slots=request.implementation_slots,
                        implementation_attempt=request.identity.implementation_attempt_id,
                        raise_on_failure=True,
                        **({"specification_pair": pair} if pair is not None else {}),
                        managed_contract=managed_contract,
                        implementation_incarnation=active.claim_incarnation if active else "",
                        **({"retry_authority": request.retry_authority} if request.retry_authority is not None else {}),
                    )
                    return AdapterOutcome(DispatchOutcome.LOCAL_COMPLETED)
                else:
                    return AdapterOutcome(DispatchOutcome.NOT_STARTED, diagnostic=f"unsupported backend type: {backend_type}")
            except CloudDestinationConflict as exc:
                reason = f"Deferred {backend_type} implementation for issue #{issue_number}: {exc}"
                actions = [reason]
                provider_label = "Codex Cloud" if backend_type == "codex-cloud" else "Claude Routine"
                request.effects.record_dispatch_stage(issue_number, f"issue.dispatch.{backend_type}", f"issue#{issue_number} {provider_label} dispatch", Outcome.DEFERRED, {"backend": backend_type, "reason": str(exc)})
                return AdapterOutcome(DispatchOutcome.DEFERRED, diagnostic=reason)
            except IssueAccountingDeferred as exc:
                actions = [str(exc)]
                request.effects.record_dispatch_stage(
                    issue_number,
                    "issue.dispatch.codex-cloud",
                    f"issue#{issue_number} Codex Cloud dispatch",
                    Outcome.DEFERRED,
                    {"backend": "codex-cloud", "reason": "accounting refused before fenced entry", "provider_started": False},
                )
                return AdapterOutcome(DispatchOutcome.DEFERRED, diagnostic=str(exc), tracking_complete=False)
            except IssuePublicationBlocked as exc:
                if backend_type != "codex-cloud" or active is None or active.claim_incarnation != exc.incarnation:
                    return AdapterOutcome(DispatchOutcome.INDETERMINATE, diagnostic="Unattributable publication conflict")
                actions = [str(exc)]
                if exc.accounting_refused:
                    publication_reason = "accounting refused before fenced entry"
                return AdapterOutcome(DispatchOutcome.NOT_STARTED, diagnostic=str(exc), publication_blocked=True)
            except IssueProviderNotStarted as exc:
                evidence = exc.evidence
                if (
                    backend_type != "codex-cloud"
                    or active is None
                    or (evidence.repository, evidence.issue_number, evidence.attempt, evidence.incarnation, evidence.adoption_id) != (request.repo_name, issue_number, request.identity.implementation_attempt_id, active.claim_incarnation, managed_contract.adoption.adoption_id)
                ):
                    return AdapterOutcome(DispatchOutcome.INDETERMINATE, diagnostic="Unattributable provider read deferral")
                actions = [f"Deferred implementation for issue #{issue_number}: {exc}"]
                return AdapterOutcome(DispatchOutcome.DEFERRED, diagnostic=str(exc), read_deferral=evidence)
            except (AutoCoderUsageLimitError, CloudSubmissionNotStartedError, FileNotFoundError, LocalPreparationNotStartedError) as exc:
                if destination and destination.explicit:
                    actions = [f"Deferred implementation for issue #{issue_number}: {exc}"]
                return AdapterOutcome(DispatchOutcome.NOT_STARTED, diagnostic=str(exc))
            except Exception as exc:
                retained = accepted_evidence(str(exc))
                if retained is not None:
                    return retained
                return AdapterOutcome(DispatchOutcome.INDETERMINATE, diagnostic=str(exc))

            if observed_acceptance:
                return observed_acceptance[-1]
            retained = accepted_evidence()
            if retained is not None:
                return retained
            assert task_only
            return AdapterOutcome(DispatchOutcome.INDETERMINATE, diagnostic="remote adapter returned without durable provider acceptance evidence")

        result = self._dispatch_guard.dispatch_candidates(request.identity, candidates, invoke, authorize_new_attempt=request.authorize_new_attempt)
        if result.publication_blocked:
            request.effects.record_dispatch_stage(
                issue_number,
                "issue.dispatch.codex-cloud",
                f"issue#{issue_number} Codex Cloud dispatch",
                Outcome.DEFERRED,
                {"backend": "codex-cloud", "reason": publication_reason, "provider_started": False},
            )
        if result.read_deferral is not None:
            evidence = result.read_deferral
            request.effects.record_dispatch_stage(
                issue_number,
                "issue.dispatch.codex-cloud",
                f"issue#{issue_number} Codex Cloud dispatch",
                Outcome.DEFERRED,
                {"backend": "codex-cloud", "reason": "github read deferred before submission", "phase": evidence.phase, "retry_at": evidence.retry_at},
            )
        return IssueDispatchExecution(result, actions)
