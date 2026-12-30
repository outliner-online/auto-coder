"""Local operator dispositions for an exact, already managed implementation Issue."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from .implementation_slots import ImplementationOwner, ImplementationSlotRepository
from .issue_destination import implementation_branch
from .managed_family import ManagedFamilyStore
from .merge_operation_state import MergeOperationIdentity, get_merge_operation_store
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .specification_adoption import SpecificationAdoptionService
from .specification_candidate_publication import specification_candidate_branch
from .specification_candidate_state import CandidateStore
from .specification_product_evidence import full_sha
from .specification_product_merge import ProductMergePolicy, product_merge_policy
from .specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, SpecificationPairStore, specification_pair_identity, workflow_repository_client
from .specification_work_state import InitialWithdrawal, TerminalDecision, WorkConflict, WorkState, WorkStateStore, WorkSuccessor
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowBindingResult, WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrPurpose


@dataclass(frozen=True)
class DispositionResult:
    status: str
    request_id: str
    terminal_request_id: str
    repository: str
    issue: int
    prior_url: str | None
    issue_url: str
    reason: str


def _subject(repository: str, issue: int, request_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not all(part not in {".", ".."} for part in repository.split("/")) or type(issue) is not int or issue < 1 or not request_id.strip():
        raise WorkConflict("A qualified repository, positive Issue number and explicit request ID are required")


class ManagedWorkDisposition:
    def __init__(
        self,
        github: GitHubClient,
        *,
        work: WorkStateStore | None = None,
        pairs: SpecificationPairStore | None = None,
        ledger_for: Callable[[str], WorkflowPrBindingRepository] = WorkflowPrBindingRepository,
        policy_for: Callable[[GitHubClient], ProductMergePolicy] = product_merge_policy,
        slots_for: Callable[[str], ImplementationSlotRepository] = lambda repo: ImplementationSlotRepository(repo, 1),
    ) -> None:
        self.github = github
        self.work = work or WorkStateStore()
        self.pairs = pairs or SpecificationPairStore()
        self.ledger_for = ledger_for
        self.policy_for = policy_for
        self.slots_for = slots_for

    def _pair(self, repository: str, issue: int) -> ResolvedSpecificationPair:
        bound = self.pairs.read(repository, issue, "operator-disposition")
        ordered = self.work.ordered_pair(repository, issue)
        if bound and ordered and bound != ordered:
            raise WorkConflict("The intake and work authorities disagree about the recorded pair")
        pair = ordered or bound
        if not pair or pair.implementation.canonical_name.casefold() != repository.casefold():
            raise WorkConflict("This Issue has no fixed managed repository pair")
        implementation, specification = pair.implementation, pair.specification
        if implementation.canonical_name.casefold() == specification.canonical_name.casefold() or not all(type(item.repository_id) is int and item.repository_id > 0 and item.target_branch for item in (implementation, specification)) or implementation.repository_id == specification.repository_id:
            raise WorkConflict("The managed pair must identify two distinct native repositories")
        return pair

    def _target(self, identity: ResolvedRepositoryIdentity) -> None:
        repository = identity.canonical_name
        owner, name = repository.split("/")
        client = workflow_repository_client(self.github, repository)
        api = client.api_for(repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
        metadata = api.repos.get(owner, name)
        if type(metadata.get("id")) is not int or metadata["id"] <= 0 or metadata["id"] != identity.repository_id or str(metadata.get("full_name", "")).casefold() != repository.casefold():
            raise WorkConflict("The native repository differs from the immutable pair")
        branch = "heads/" + identity.target_branch
        ref = api.git.get_ref(owner, name, branch)
        obj = ref.get("object") or {}
        if not identity.target_branch or ref.get("ref") != "refs/" + branch or obj.get("type") != "commit":
            raise WorkConflict("The designated repository branch cannot be confirmed")
        full_sha(obj.get("sha"))

    def _issue(self, repository: str, number: int, *, require_open: bool = False) -> int:
        client = workflow_repository_client(self.github, repository)
        client.invalidate_issue_reads_for_adjudication(repository)
        native = client.get_issue_dispatch_snapshot_strict(repository, number)
        api_url = "https://api.github.com/repos/" + repository
        issue_url = f"{api_url}/issues/{number}"
        html_url = f"https://github.com/{repository}/issues/{number}"
        if (
            "pull_request" in native
            or type(native.get("number")) is not int
            or native["number"] != number
            or type(native.get("id")) is not int
            or native["id"] < 1
            or str(native.get("repository_url", "")).casefold() != api_url.casefold()
            or str(native.get("url", "")).casefold() != issue_url.casefold()
            or str(native.get("html_url", "")).casefold() != html_url.casefold()
            or native.get("state") not in {"open", "closed"}
        ):
            raise WorkConflict("The native resource does not identify the requested repository-qualified Issue")
        if require_open and native["state"] != "open":
            raise WorkConflict("A new successor must be an open implementation Issue")
        return int(native["id"])

    def _role(self, pair: ResolvedSpecificationPair, issue: int, purpose: WorkflowPrPurpose) -> WorkflowBindingResult:
        owner = pair.implementation.canonical_name
        remote = owner if purpose is WorkflowPrPurpose.IMPLEMENTATION else pair.specification.canonical_name
        return self.ledger_for(remote).get_active(issue, purpose, implementation_repository=owner)

    def _confirm_unmerged(self, pair: ResolvedSpecificationPair, binding: WorkflowPrBinding, *, opened: bool) -> None:
        owner = pair.implementation.canonical_name
        assert binding.pr_number is not None
        pr = self.github.get_pull_request_metadata_strict(owner, binding.pr_number)
        base, head = pr.get("base") or {}, pr.get("head") or {}
        target, source = base.get("repo") or {}, head.get("repo") or {}
        if (
            type(pr.get("number")) is not int
            or pr["number"] != binding.pr_number
            or str(target.get("full_name", "")).casefold() != owner.casefold()
            or type(target.get("id")) is not int
            or target["id"] != pair.implementation.repository_id
            or base.get("ref") != binding.target_branch
            or str(source.get("full_name", "")).casefold() != binding.head_repository.casefold()
            or head.get("ref") != binding.head_ref
            or pr.get("merged") is not False
            or pr.get("state") != ("open" if opened else "closed")
        ):
            raise WorkConflict("The product PR or its delivery changed during cancellation; reconcile again")
        sha = full_sha(head.get("sha"))
        if opened:
            routes = self.github.get_pr_merge_routes_strict(owner, binding.pr_number)
            if (routes.repository.casefold(), routes.pr_number, routes.head_sha) != (owner.casefold(), binding.pr_number, sha) or routes.queued or routes.auto_merge:
                raise WorkConflict("An unconfirmed or armed native merge route prevents cancellation")

    @staticmethod
    def _decision(terminal: TerminalDecision, repository: str, request_id: str) -> DispositionResult:
        return DispositionResult(terminal.kind, request_id, terminal.request_id, repository, terminal.issue_number, None, f"https://github.com/{repository}/issues/{terminal.issue_number}", terminal.reason)

    def _finish_withdrawal(self, terminal: TerminalDecision, withdrawal: InitialWithdrawal | None, *, check_only: bool = False) -> None:
        recorded = self.work.initial_withdrawal(terminal.request_id)
        if not recorded and not withdrawal:
            return
        if not recorded or (not check_only and recorded[1] != withdrawal):
            raise WorkConflict("Retry with the original specification PR, head and owner evidence")
        binding_id, evidence = recorded
        operation = self.work.specification(binding_id)
        if not operation or operation.state != "withdrawn" or operation.binding.pr_number != evidence.pr_number or operation.binding.members != (terminal.issue_number,) or operation.binding.implementation_repository.casefold() != terminal.repository:
            raise WorkConflict("The recorded withdrawal does not identify this cancelled work")
        binding = operation.binding
        ledger = self.ledger_for(binding.repository)
        if ledger.published_withdrawal_complete(binding):
            return
        if not check_only:
            result = ledger.retire(binding_id, prepared_binding=binding)
            if result.disposition == WorkflowBindingDisposition.CONFIRMED and ledger.published_withdrawal_complete(binding):
                return
        raise WorkConflict("Cancellation recorded, specification role retirement pending. Retry the identical cancellation request")

    def _initial_merged(self, pair: ResolvedSpecificationPair, binding: WorkflowPrBinding, withdrawal: InitialWithdrawal) -> bool:
        spec, number = binding.repository, withdrawal.pr_number
        planning = workflow_repository_client(self.github, spec)
        routes = planning.get_pr_merge_routes_strict(spec, number)
        if (routes.repository, routes.pr_number, routes.head_sha) != (spec, number, withdrawal.head_sha) or routes.queued is not False or routes.auto_merge is not False:
            raise WorkConflict("Changed or armed specification merge route")
        pr = planning.get_pull_request_metadata_strict(spec, number)
        base, head = pr["base"], pr["head"]
        if (
            type(pr.get("number")) is not int
            or pr["number"] != number
            or head["sha"] != withdrawal.head_sha
            or (base["ref"], head["ref"]) != (binding.target_branch, binding.head_ref)
            or any(side["repo"]["full_name"] != spec or type(side["repo"]["id"]) is not int or side["repo"]["id"] != pair.specification.repository_id for side in (base, head))
        ):
            raise WorkConflict("The native specification PR, repository, branches or exact head changed")
        if pr.get("merged") is True:
            return True
        if pr.get("merged") is not False or pr.get("merged_at") is not None or pr.get("state") not in {"open", "closed"} or pr.get("auto_merge") is not None:
            raise WorkConflict("Native specification non-delivery cannot be confirmed")
        return False

    def _cancel_initial(self, pair: ResolvedSpecificationPair, state: WorkState, native_id: int, request_id: str, reason: str, withdrawal: InitialWithdrawal) -> TerminalDecision:
        owner, spec = pair.implementation.canonical_name, pair.specification.canonical_name
        issue = state.issue_number
        op = self.work.specification(state.hold) if state.hold else None
        plan = ManagedFamilyStore(self.work, existing=True).by_root(owner, issue)
        if not op or op.pair != pair or not plan or plan.tracking or plan.pair != pair or plan.root.native_id != native_id or self.work.native_issue_id(owner, issue) != native_id:
            raise WorkConflict("No matching held standalone specification submission")
        binding = op.binding
        attempt = plan.group_attempt((issue,))
        if (
            binding.binding_id != state.hold
            or binding.members != (issue,)
            or binding.publication_attempt != attempt
            or binding.pr_number != withdrawal.pr_number
            or binding.head_repository != spec
            or binding.head_ref != specification_candidate_branch(attempt)
            or binding.successor_of is not None
            or binding.family_issue is not None
            or binding.member_family_issues
            or self.pairs.read(owner, issue, attempt, pair.implementation.repository_id) != pair
            or self.work.ordered_pair(owner, issue) != pair
            or self.work.history(owner, issue)
        ):
            raise WorkConflict("The published PR is not this standalone Issue's initial specification")
        self.work._check_binding(binding, pair)
        ledger = self.ledger_for(spec)
        lock = lock_path(spec, ledger.path, "specification-publication", binding.binding_id)
        ensure_lock_directory(lock)
        with file_lock(lock):
            winner = self.work.work(owner, issue).terminal
            if winner and winner.kind == "cancelled" and (winner.request_id, winner.reason) == (request_id, reason):
                self._finish_withdrawal(winner, withdrawal)
                return winner
            ledger.require_published_claim(binding)
            self._target(pair.specification)
            merged = self._initial_merged(pair, binding, withdrawal)
            operations = get_merge_operation_store()
            identity = MergeOperationIdentity("https://api.github.com", spec, withdrawal.pr_number)
            # A review or an authorization can arrive without advancing the work generation.
            with CandidateStore.inspect_initial_review(specification_pair_identity(pair), attempt, issue, binding.binding_id) as approved:
                if not (merged or approved or op.ticket or op.state == "authorized" or self.work.possible_spec_merge(binding.binding_id)):
                    with operations.inspect_external(identity, fence=True, attempt_scope="specification:" + binding.binding_id, require_inactive=True):
                        decision = self.work.cancel(owner, issue, request_id, reason, pair=pair, native_id=native_id, expected_generation=state.generation, initial=(op, withdrawal, ledger))
                    self._finish_withdrawal(decision, withdrawal)
                    return decision
            # Release the candidate transaction before reconciliation. Only the existing
            # adoption authority can confirm integration or retire an outstanding send.
            from .specification_merge_runtime import specification_candidates_for_pair

            outcome = SpecificationAdoptionService(specification_candidates_for_pair(self.github, pair), self.work, merge_operations=operations).reconcile(binding.binding_id)
            raise WorkConflict(f"Specification reconciliation {outcome.status}: {outcome.reason}. No initial cancellation recorded")

    def cancel(self, repository: str, issue: int, request_id: str, reason: str, *, withdrawal: InitialWithdrawal | None = None) -> DispositionResult:
        _subject(repository, issue, request_id)
        if not reason.strip():
            raise WorkConflict("Cancellation requires an attributable reason")
        pair = self._pair(repository, issue)
        owner = pair.implementation.canonical_name
        state = self.work.work(owner, issue)
        if state.terminal:
            if state.terminal.kind == "cancelled" and (state.terminal.request_id != request_id or state.terminal.reason != reason):
                raise WorkConflict("A different cancellation already owns this Issue")
            if state.terminal.kind == "cancelled":
                self._finish_withdrawal(state.terminal, withdrawal)
            return self._decision(state.terminal, owner, request_id)
        if withdrawal and (not state.hold or state.adopted or state.reservation):
            raise WorkConflict("Initial withdrawal requires held unadopted work without product finalization")
        self._target(pair.implementation)
        native_id = self._issue(owner, issue)
        if state.reservation:
            final = self.work.final(state.reservation)
            if not final:
                raise WorkConflict("The outstanding finalization cannot be identified")
            if final.target.kind == "no_change":
                recovered = self.policy_for(self.github).reconcile_finalization(final)
                if isinstance(recovered, TerminalDecision):
                    return self._decision(recovered, owner, request_id)
                if recovered.state != "released":
                    raise WorkConflict("A product disposition still awaits reconciliation")
        role = self._role(pair, issue, WorkflowPrPurpose.IMPLEMENTATION)
        if withdrawal:
            if role.disposition != WorkflowBindingDisposition.NOT_FOUND or self.work.retained_product_prs(owner, issue) or self.ledger_for(owner).implementation_history(issue):
                raise WorkConflict("Resolve the conflicting product publication before initial withdrawal")
            return self._decision(self._cancel_initial(pair, state, native_id, request_id, reason, withdrawal), owner, request_id)
        if role.disposition is WorkflowBindingDisposition.CONFIRMED and role.binding and role.binding.pr_number:
            binding = role.binding
            if (
                binding.members != (issue,)
                or binding.repository != owner
                or binding.implementation_repository != owner
                or binding.purpose != WorkflowPrPurpose.IMPLEMENTATION.value
                or binding.state != "confirmed"
                or binding.target_branch != implementation_branch(pair.implementation, issue)
                or binding.specification_repository != pair.specification.canonical_name
                or binding.specification_branch != pair.specification.target_branch
            ):
                raise WorkConflict("The implementation PR role differs from the fixed work identity")
            assert binding.pr_number is not None
            outcome = self.policy_for(self.github).reconcile(owner, binding.pr_number)
            if outcome.decision and outcome.status == "delivered":
                return self._decision(outcome.decision, owner, request_id)
            if not outcome.open_for_attempt and not outcome.closed_without_delivery:
                raise WorkConflict(outcome.reason)
            self._confirm_unmerged(pair, binding, opened=outcome.open_for_attempt)
        elif role.disposition is not WorkflowBindingDisposition.NOT_FOUND or self.work.retained_product_prs(owner, issue):
            raise WorkConflict(role.diagnostic or "The implementation publication is unresolved")
        # Only transitions consumed by this reconciliation may change our original
        # generation. A new hold, adoption, finalization or terminal winner orders first.
        current = self.work.work(owner, issue)
        if current.terminal:
            if current.terminal.kind != "delivered" and (current.terminal.request_id != request_id or current.terminal.reason != reason):
                raise WorkConflict("Another disposition won the cancellation race")
            if current.terminal.kind == "cancelled":
                self._finish_withdrawal(current.terminal, withdrawal)
            return self._decision(current.terminal, owner, request_id)
        expected = state.generation + int(bool(state.reservation and current.reservation is None))
        if current.adopted != state.adopted or current.hold != state.hold or current.generation != expected:
            raise WorkConflict("The work changed during cancellation; reconcile again")
        try:
            decision = self.work.cancel(owner, issue, request_id, reason, pair=pair, native_id=native_id, expected_generation=current.generation)
        except WorkConflict:
            # Another worker may have committed delivery between the last native
            # observation and our ordered write. Report that immutable winner.
            winner = self.work.work(owner, issue).terminal
            if not winner or winner.kind != "delivered":
                raise
            decision = winner
        return self._decision(decision, owner, request_id)

    @staticmethod
    def _new_work(edge: WorkSuccessor) -> DispositionResult:
        return DispositionResult("successor_registered", edge.request_id, edge.prior_request, edge.pair.implementation.canonical_name, edge.issue, edge.url(edge.prior), edge.url(edge.issue), "")

    def register_successor(self, repository: str, prior: int, issue: int, request_id: str) -> DispositionResult:
        _subject(repository, prior, request_id)
        _subject(repository, issue, request_id)
        if prior == issue:
            raise WorkConflict("Reopening a terminal Issue cannot create a successor")
        existing = self.work.successor_request(request_id)
        if existing:
            if (existing.pair.implementation.canonical_name.casefold(), existing.prior, existing.issue) != (repository.casefold(), prior, issue):
                raise WorkConflict("This successor request already identifies different work")
            return self._new_work(existing)
        pair = self._pair(repository, prior)
        owner = pair.implementation.canonical_name
        terminal = self.work.work(owner, prior).terminal
        if not terminal:
            raise WorkConflict("The explicit successor requires a terminal predecessor")
        if terminal.kind == "cancelled":
            self._finish_withdrawal(terminal, None, check_only=True)
        self._target(pair.implementation)
        self._target(pair.specification)
        prior_id = self._issue(owner, prior)
        native_id = self._issue(owner, issue, require_open=True)
        for purpose in WorkflowPrPurpose:
            if self._role(pair, issue, purpose).disposition != WorkflowBindingDisposition.NOT_FOUND:
                raise WorkConflict("The proposed successor already has an active or unresolved PR role")
        if self.slots_for(owner).active_execution_ids(ImplementationOwner("issue", issue)):
            raise WorkConflict("The proposed successor already has an implementation execution")
        edge = WorkSuccessor(request_id, pair, prior, issue, terminal.request_id, prior_id, native_id)
        return self._new_work(self.work.register_successor(edge, self.pairs))
