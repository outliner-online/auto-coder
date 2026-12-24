"""Resolve managed implementation contracts from the ordered adoption and immutable Git objects."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .implementation_slots import ImplementationOwner, ImplementationSlotRepository
from .issue_destination import implementation_branch, retained_destination
from .issue_dispatch import DispatchOutcome, DispatchResult, IssueAttemptIdentity, IssueDispatchGuard
from .issue_stage_routing import ImplementationRetryRequest, IssueStageRoutingStore
from .local_job_handoff import LocalJobRecord, LocalJobStore
from .prompt_loader import render_prompt
from .specification_artifact import SpecificationArtifactReference, SpecificationArtifactResult, SpecificationArtifactSuccess, parse_specification_artifact, validate_artifact_reference
from .specification_repository import ResolvedSpecificationPair
from .specification_work_state import AdoptedRevision, WorkStateStore
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrPurpose


class ManagedContractUnavailable(ValueError):
    """Managed implementation work must wait for its complete, attributable specification."""


@dataclass(frozen=True)
class SupervisedRetry:
    """Request scoped to a validated automatic successor or explicit operator dispatch."""

    authority: ImplementationRetryRequest
    routing: IssueStageRoutingStore
    manual: bool = False


_execution_adoption: ContextVar[tuple[AdoptedRevision | None, SupervisedRetry | None]] = ContextVar("implementation_execution_adoption", default=(None, None))
_verified_artifacts: ContextVar[dict[tuple[int, AdoptedRevision], tuple[object, SpecificationArtifactSuccess]] | None] = ContextVar("ordinary_verified_implementation_artifacts", default=None)


@contextmanager
def reuse_verified_implementation_artifacts() -> Iterator[None]:
    """Reuse only verified immutable Git bytes in one ordinary rendering pass.

    Active adoption, family, role and native PR checks still execute on every
    resolution. This scope accepts no supplied artifact or authority object.
    """
    token = _verified_artifacts.set({})
    try:
        yield
    finally:
        _verified_artifacts.reset(token)


@contextmanager
def bind_execution_adoption(adopted: AdoptedRevision | None, *, supervised_retry: SupervisedRetry | None = None) -> Iterator[None]:
    """Fence nested provider admissions against the actual enclosing execution's durable decision."""
    token = _execution_adoption.set((adopted, supervised_retry))
    try:
        yield
    finally:
        _execution_adoption.reset(token)


def is_operator_dispatch(retry: ImplementationRetryRequest | None) -> bool:
    """Only the enclosing implementation service can designate an operator retry."""
    _, scope = _execution_adoption.get()
    return scope is not None and scope.manual and scope.authority == retry


def owns_supervised_retry(adoption: AdoptedRevision, retry: ImplementationRetryRequest | None, slots: ImplementationSlotRepository | None, execution_id: str) -> bool:
    """Match the enclosing service decision and the still-active retry lease."""
    admitted, scope = _execution_adoption.get()
    if retry is None:
        return scope is None
    if admitted != adoption or scope is None or scope.authority != retry or not slots:
        return False
    if retry.repository != adoption.repository or retry.target_number != adoption.issue_number or not execution_id:
        return False
    if retry.status != "owned" or retry.confirmed_unstarted or retry.ownership_reference != execution_id or scope.routing.retry_request(retry.request_id) != retry:
        return False
    owner = ImplementationOwner("issue", adoption.issue_number)
    return slots.repo_name == adoption.repository and slots.current_execution_id(owner) == execution_id and slots.retry_acquisition_reference(owner, retry.request_id, retry.attempt_id, retry.generation) == execution_id


@contextmanager
def _checked() -> Iterator[None]:
    try:
        yield
    except ManagedContractUnavailable:
        raise
    except Exception as exc:
        raise ManagedContractUnavailable(f"Managed implementation authority is unavailable ({type(exc).__name__}): {exc}") from exc


@dataclass(frozen=True)
class ManagedImplementationContract:
    adoption: AdoptedRevision
    artifact: SpecificationArtifactSuccess
    binding: WorkflowPrBinding | None = None

    def navigation(self) -> str:
        """Render immutable GitHub navigation suitable for the product PR."""
        ref = self.artifact.reference
        repo, number = ref.specification_repository, self.adoption.pr_number
        return f"Specification: [{repo}@{ref.commit}/{ref.path}](https://github.com/{repo}/blob/{ref.commit}/{ref.path})\nSpecification PR: [{repo}#{number}](https://github.com/{repo}/pull/{number})"

    def render(self) -> str:
        """Render the same complete, verified source and explicit obligations to every consumer."""
        requirements = "\n".join(f"{req.requirement_id}: {req.text}" for req in self.artifact.manifest.requirements)
        return render_prompt(
            "issue.adopted_contract",
            repository=self.adoption.repository,
            issue_number=self.adoption.issue_number,
            adoption_id=self.adoption.adoption_id,
            navigation=self.navigation(),
            requirements=requirements,
            document=self.artifact.text,
            include_header=False,
        )


def _reference(adopted: AdoptedRevision) -> SpecificationArtifactReference:
    return SpecificationArtifactReference(adopted.pair.implementation.canonical_name, adopted.pair.specification.canonical_name, adopted.issue_number, adopted.commit, adopted.path)


def _object_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", value):
        raise ManagedContractUnavailable("GitHub returned an invalid immutable Git object identity")
    return value


def _tree_entry(api: Any, owner: str, name: str, tree_sha: str, filename: str) -> Mapping[str, Any]:
    result = api.git.get_tree(owner, name, tree_sha)
    entries = result.get("tree")
    if result.get("sha") != tree_sha or result.get("truncated") is not False or not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        raise ManagedContractUnavailable("The adopted specification Git tree is incomplete or mismatched")
    matches = [entry for entry in entries if entry["path"] == filename]
    if len(matches) != 1:
        raise ManagedContractUnavailable("The adopted specification path is missing or ambiguous")
    return matches[0]


def read_native_implementation_artifact(github: Any, adopted: AdoptedRevision) -> SpecificationArtifactResult:
    """Read through the S-scoped controller credential without providing an S worktree to the provider."""
    ref = _reference(adopted)
    authority = adopted.pair.specification
    invalid = validate_artifact_reference(authority.canonical_name, ref)
    if invalid:
        return invalid
    owner, name = authority.canonical_name.split("/")
    from .specification_repository import workflow_repository_client

    planning_client = workflow_repository_client(github, authority.canonical_name)
    api = planning_client.api_for(authority.canonical_name, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
    identity = api.repos.get(owner, name)
    if identity.get("full_name") != authority.canonical_name or authority.repository_id is not None and identity.get("id") != authority.repository_id:
        raise ManagedContractUnavailable("The specification repository does not match its admitted identity")
    commit = api.git.get_commit(owner, name, ref.commit)
    if commit.get("sha") != ref.commit:
        raise ManagedContractUnavailable("The specification commit differs from the adopted commit")
    directory_name, filename = ref.path.split("/")
    directory = _tree_entry(api, owner, name, _object_id(commit["tree"]["sha"]), directory_name)
    if (directory.get("type"), directory.get("mode")) != ("tree", "040000"):
        raise ManagedContractUnavailable("The adopted specification directory is not a Git tree")
    entry = _tree_entry(api, owner, name, _object_id(directory["sha"]), filename)
    if entry.get("type") != "blob" or entry.get("mode") not in {"100644", "100755"}:
        raise ManagedContractUnavailable("The adopted specification path is not a regular file")
    sha = _object_id(entry["sha"])
    raw = api.git.get_blob(owner, name, sha)
    if raw.get("sha") != sha or raw.get("encoding") != "base64" or not isinstance(raw.get("content"), str):
        raise ManagedContractUnavailable("The adopted specification blob is unavailable or mismatched")
    contents = base64.b64decode("".join(raw["content"].splitlines()), validate=True)
    git_object = f"blob {len(contents)}\0".encode("ascii") + contents
    digest = hashlib.new("sha1" if len(sha) == 40 else "sha256", git_object).hexdigest()
    if type(raw.get("size")) is not int or raw["size"] != len(contents) or digest != sha:
        raise ManagedContractUnavailable("The adopted specification blob failed its size or Git object identity check")
    return parse_specification_artifact(ref, contents)


class ManagedImplementationContracts:
    """Resolve only registered product work. A missing contract for known work is always a deferral."""

    def __init__(
        self, github: Any = None, *, work: WorkStateStore | None = None, ledger_for: Callable[[str], WorkflowPrBindingRepository] = WorkflowPrBindingRepository, artifact_reader: Callable[[AdoptedRevision], SpecificationArtifactResult] | None = None, dispatch_guard: IssueDispatchGuard | None = None
    ) -> None:
        self._github = github
        self.ledger_for = ledger_for
        self.dispatch_guard = dispatch_guard or IssueDispatchGuard()
        with _checked():
            self.work = work or WorkStateStore()
        self.artifact_reader = artifact_reader or (lambda adopted: read_native_implementation_artifact(self.github, adopted))
        self._native_artifact_reader = self.artifact_reader if artifact_reader is None else None

    @property
    def github(self) -> Any:
        if self._github is None:
            from .util.gh_cache import GitHubClient

            self._github = GitHubClient.get_instance()
        return self._github

    def _require_family(self, repository: str, number: int, *, generation: str | None = None, adoption: str | None = None, recovery: bool = False, dispatch: bool = False, check_open: bool = False) -> int | None:
        from .managed_family_admission import registered_issue_gate
        from .recovered_family_validation import recovered_family_gate

        if recovery:
            gate = recovered_family_gate(self._github, repository, number, work=self.work)
        else:
            gate = registered_issue_gate(self._github, repository, number, work=self.work, check_open=dispatch or check_open, check_dependencies=dispatch, for_start=dispatch)
        if gate is None:
            raise ManagedContractUnavailable("No submitted specification plan owns this Issue; submit the fixed Objective and await specification adoption")
        if not gate.eligible or generation is not None and gate.generation != generation or adoption is not None and gate.adoption_id != adoption:
            raise ManagedContractUnavailable(f"Submitted family does not authorize this implementation: {gate.reason}") from gate.failure
        return gate.native_id

    @_checked()
    def admitted_baseline(self, repository: str, number: int, *, cloud_owner: bool = False) -> AdoptedRevision:
        state = self.work.work(repository, number)
        if not state.adopted or state.terminal:
            raise ManagedContractUnavailable("The Issue has no active adopted specification for implementation")
        native_id = self._require_family(repository, number, adoption=state.adopted.adoption_id)
        if cloud_owner:
            # The provider task is associated with a native Issue. Authenticate
            # that identity when claiming its publication or sending a reminder.
            from .managed_family import _link

            snapshot = self.github.get_issue_dispatch_snapshot_strict(repository, number, fresh=True)
            if _link(repository, snapshot) != (number, native_id) or snapshot.get("state") != "open":
                raise ManagedContractUnavailable("The cloud task no longer owns an open Issue")
            self._require_family(repository, number, adoption=state.adopted.adoption_id)
        return state.adopted

    @_checked()
    def settled_predecessor(self, repository: str, issue: int, adoption: str, generation: str, jobs: LocalJobStore | None, routing: IssueStageRoutingStore, *, manual_retry: bool = False) -> LocalJobRecord | None:
        """Prove a cross-adoption local transition, never infer settlement from an idle slot."""
        from .cloud_manager import CloudManager
        from .cloud_run import CloudRunRepository
        from .local_job_handoff import InvocationOutcome, LocalJobState
        from .managed_family import ManagedFamilyStore
        from .managed_family_admission import _revision_matches, adopted_implementation_generation
        from .specification_repository import SpecificationPairStore, specification_pair_identity

        state = self.work.work(repository, issue)
        current = state.adopted
        history = self.work.history(repository, issue)
        plan = ManagedFamilyStore(self.work, existing=True).for_issue(repository, issue)
        if not current or current.adoption_id != adoption or history[-1] != current or state.hold or state.reservation or state.terminal or not plan or adopted_implementation_generation(plan, issue, current) != generation:
            raise ManagedContractUnavailable("The active adoption or family changed")
        jobs = jobs or LocalJobStore()
        evidence = jobs.issue_job_evidence(repository, issue)
        receipts = self.dispatch_guard.local_issue_handoffs(repository, issue)
        if not evidence and not receipts and not self.work.retained_implementation_work(repository, issue):
            return None
        if evidence and all(entry.job.adopted_specification_id == adoption for entry in evidence):
            return None
        if not evidence or len(evidence) != len(receipts):
            raise ManagedContractUnavailable("Unresolved provider handoff or missing local result")
        retries = routing.retry_requests(repository, issue)
        owned = {(prior.attempt_id, prior.generation, prior.ownership_reference) for prior in retries if prior.status == "owned" and not prior.confirmed_unstarted and prior.generation != generation}
        transferred = {(entry.job.upstream_attempt, entry.job.owner_generation, entry.job.implementation_execution_id) for entry in evidence if not entry.job.upstream_attempt.isdigit() and entry.job.adopted_specification_id != adoption}
        if owned != transferred:
            raise ManagedContractUnavailable("Prior retry ownership and settled job evidence disagree")
        prior = {revision.adoption_id: revision for revision in history[:-1]}
        remaining = {receipt.identity.implementation_attempt_id: receipt for receipt in receipts}
        predecessor = None
        for entry in evidence:
            job = entry.job
            receipt = remaining.pop(job.upstream_attempt, None)
            if not receipt or receipt.identity.full_repository_name != repository or receipt.claim_incarnation != job.upstream_incarnation or receipt.backend_name != job.backend_name:
                raise ManagedContractUnavailable("The local job does not own the retained handoff")
            if job.adopted_specification_id == adoption:
                if not any(r.status == "owned" and not r.confirmed_unstarted and r.generation == generation and r.attempt_id == job.upstream_attempt and r.ownership_reference == job.implementation_execution_id for r in retries):
                    raise ManagedContractUnavailable("The current handoff lacks its owned retry")
                if self.work.implementation_attempt_adoption(repository, issue, job.upstream_attempt, job.upstream_incarnation) != adoption or self.work.implementation_attempt_adoption(repository, issue, "slot-execution", job.implementation_execution_id) != adoption:
                    raise ManagedContractUnavailable("The current handoff lacks its original pins")
                continue
            predecessor = job
            old = prior.get(job.adopted_specification_id)
            if not old or not _revision_matches(self.work, plan, issue, old) or adopted_implementation_generation(plan, issue, old) != job.owner_generation:
                raise ManagedContractUnavailable("The predecessor does not match this submitted member")
            slot_pin = self.work.implementation_attempt_adoption(repository, issue, "slot-execution", job.implementation_execution_id)
            attempt_pin = self.work.implementation_attempt_adoption(repository, issue, job.upstream_attempt, job.upstream_incarnation)
            if not job.runner_owner or not job.owner_incarnation or not job.execution_incarnation or slot_pin != old.adoption_id or attempt_pin != old.adoption_id:
                raise ManagedContractUnavailable("The predecessor lacks exact execution and attempt pins")
            if job.state != LocalJobState.SETTLED or not job.provider_entered or any(effect.state != "skipped" for effect in entry.effects) or job.invocation_outcome != InvocationOutcome.CANNOT_FIX:
                raise ManagedContractUnavailable("The prior implementation or publication is not settled without effects")
            artifact = jobs.get_execution_result_artifact(job.job_id, job.execution_incarnation)
            if not artifact or artifact.job_id != job.job_id or artifact.execution_incarnation != job.execution_incarnation or artifact.artifact_id != job.result_reference or artifact.outcome != job.invocation_outcome or artifact.output != "CANNOT_FIX":
                raise ManagedContractUnavailable("Missing exact predecessor result")
            pair = old.pair
            if SpecificationPairStore().read(repository, issue, job.upstream_attempt) != pair or job.specification_pair_identity != specification_pair_identity(pair) or (job.specification_repository, job.specification_branch) != (pair.specification.canonical_name, pair.specification.target_branch):
                raise ManagedContractUnavailable("The retained repository pair does not match")
            branch = implementation_branch(pair.implementation, issue, guard=self.dispatch_guard, known_explicit=job.explicit_destination)
            if job.implementation_target_branch != branch or job.source_ref != f"refs/remotes/origin/{branch}" or not job.publication_remote or not re.fullmatch("[a-f0-9]{40}", job.source_commit) or hashlib.sha256(job.invocation_input.encode()).hexdigest() != job.input_identity:
                raise ManagedContractUnavailable("The predecessor source is not attributable")
        role = self.ledger_for(repository).get_active(issue, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=repository)
        retained = self.work.retained_product_prs(repository, issue)
        if role.disposition != WorkflowBindingDisposition.NOT_FOUND or retained:
            binding = role.binding
            if (
                not manual_retry
                and role.disposition is WorkflowBindingDisposition.CONFIRMED
                and binding
                and binding.pr_number
                and binding.members == (issue,)
                and binding.publication_attempt == evidence[-1].job.job_id
                and evidence[-1].job.adopted_specification_id == adoption
                and retained == (binding.pr_number,)
                and self.work.retained_implementation_binding(repository, binding.pr_number) == binding.binding_id
            ):
                # This is the current handoff's own publication. Only suppress a duplicate.
                return predecessor
            raise ManagedContractUnavailable("Implementation publication requires reconciliation")
        if CloudManager(repository).read_bindings_strict().get(str(issue)) or CloudRunRepository(repository).list_for_issue(issue):
            raise ManagedContractUnavailable("Provider ownership requires reconciliation")
        if self.work.work(repository, issue) != state:
            raise ManagedContractUnavailable("Adoption changed during successor admission")
        # Once a successor exists, further explicit requests belong to the
        # usual same-adoption retry service, including its live-writer checks.
        if manual_retry and evidence[-1].job.adopted_specification_id == adoption:
            return None
        return predecessor

    @_checked()
    def admit_execution(self, repository: str, issue_number: int, execution_id: str, generation: str, slots: ImplementationSlotRepository, *, inherited: bool) -> AdoptedRevision:
        """Pin a controller-owned slot before nested provider selection or a direct fallback can run."""
        state = self.work.work(repository, issue_number)
        self._require_family(repository, issue_number, generation=generation, adoption=state.adopted.adoption_id if state.adopted else None, dispatch=True)
        if not state.adopted or state.terminal:
            raise ManagedContractUnavailable("The work has no active adopted specification for implementation")
        owner = ImplementationOwner("issue", issue_number)
        if slots.repo_name.casefold() != repository.casefold() or not execution_id or execution_id not in slots.active_execution_ids(owner) or slots.implementation_generation(owner) != generation:
            raise ManagedContractUnavailable("The managed work does not own this exact active execution and generation")
        self.work.pin_implementation_attempt(state.adopted, "slot-execution", execution_id, require_existing=inherited)
        return state.adopted

    @_checked()
    def retained_retry(self, authority: ImplementationRetryRequest) -> DispatchResult:
        """Read an accepted handoff after its launch slot has finished, without admitting another invocation."""
        repo, issue = authority.repository, authority.target_number
        if authority.status != "owned" or not authority.ownership_reference:
            raise ManagedContractUnavailable("The retry has no owned execution")
        adoption = self.work.implementation_attempt_adoption(repo, issue, "slot-execution", authority.ownership_reference)
        if not adoption:
            raise ManagedContractUnavailable("The retry execution has no recorded specification")
        self._require_family(repo, issue, generation=authority.generation, adoption=adoption)
        owner, name = repo.split("/", 1)
        identity = IssueAttemptIdentity(owner, name, issue, authority.attempt_id)
        receipt = self.dispatch_guard.inspect(identity, import_legacy=False)
        if receipt is None or receipt.outcome not in {DispatchOutcome.LOCAL_COMPLETED, DispatchOutcome.LOCAL_ACCEPTED, DispatchOutcome.REMOTE_ACCEPTED} or not receipt.claim_incarnation:
            raise ManagedContractUnavailable("The finished retry execution has no confirmed provider receipt")
        if receipt.outcome in {DispatchOutcome.LOCAL_ACCEPTED, DispatchOutcome.REMOTE_ACCEPTED} and not receipt.provider_reference:
            raise ManagedContractUnavailable("The accepted retry receipt has no provider reference")
        if receipt.provider == "codex-cloud":
            from .cloud_issue_destination import require_cloud_history

            require_cloud_history(repo, issue, self.dispatch_guard.bound_destination(identity))
        self.resolve_attempt(repo, issue, authority.attempt_id, incarnation=receipt.claim_incarnation, expected_adoption_id=adoption)
        return receipt

    @_checked()
    def current(self, repository: str, issue_number: int, *, expected_adoption_id: str | None = None) -> ManagedImplementationContract:
        state = self.work.work(repository, issue_number)
        adopted = state.adopted
        if state.terminal or adopted is None or (expected_adoption_id is not None and expected_adoption_id != adopted.adoption_id):
            raise ManagedContractUnavailable("The work has no matching active adopted specification")
        cache = _verified_artifacts.get() if self.artifact_reader is self._native_artifact_reader else None
        key = (id(self.github), adopted) if cache is not None else None
        cached = cache.get(key) if cache is not None and key is not None else None
        artifact: SpecificationArtifactResult = cached[1] if cached is not None else self.artifact_reader(adopted)
        if not isinstance(artifact, SpecificationArtifactSuccess):
            raise ManagedContractUnavailable(f"The complete adopted specification could not be read: {artifact.detail}")
        if artifact.reference != _reference(adopted) or artifact.manifest.issue_number != issue_number or not artifact.manifest.explicit_contract_valid or not artifact.manifest.requirements:
            raise ManagedContractUnavailable("The artifact does not identify the complete adopted specification")
        fresh = self.work.work(repository, issue_number)
        if fresh.adopted != adopted or fresh.terminal:
            raise ManagedContractUnavailable("The adopted specification changed while reading its contract")
        if cache is not None and key is not None:
            cache[key] = (self.github, artifact)
        return ManagedImplementationContract(adopted, artifact)

    @_checked()
    def resolve_attempt(
        self, repository: str, issue_number: int, attempt_id: str, *, incarnation: str = "", expected_pair: ResolvedSpecificationPair | None = None, expected_adoption_id: str | None = None, slots: ImplementationSlotRepository | None = None, recovery: bool = False, for_start: bool | None = None
    ) -> ManagedImplementationContract:
        """Bind a controller-admitted attempt before invocation; a restarted attempt must still own this oracle."""
        self._require_family(repository, issue_number, adoption=expected_adoption_id, recovery=recovery)
        admitted, _ = _execution_adoption.get()
        if admitted:
            if (admitted.repository.casefold(), admitted.issue_number) != (repository.casefold(), issue_number) or expected_adoption_id not in (None, admitted.adoption_id):
                raise ManagedContractUnavailable("The provider attempt does not match the enclosing work's admitted specification")
            expected_adoption_id = admitted.adoption_id
        if not isinstance(attempt_id, str) or not attempt_id.strip() or not isinstance(incarnation, str) or not incarnation.strip():
            raise ManagedContractUnavailable("An admitted implementation attempt and its execution incarnation are required")
        owner = ImplementationOwner("issue", issue_number)
        organization, name = repository.split("/", 1)
        identity = IssueAttemptIdentity(organization, name, issue_number, attempt_id)

        def authority() -> str | None:
            if slots and slots.repo_name.casefold() == repository.casefold() and slots.current_execution_id(owner) == incarnation and incarnation in slots.active_execution_ids(owner):
                return "entry"
            return self.dispatch_guard.contract_admission(identity, incarnation)

        if authority() is None:
            raise ManagedContractUnavailable("No active controller ownership matches this exact implementation attempt and incarnation")
        contract = self.current(repository, issue_number, expected_adoption_id=expected_adoption_id)
        if expected_pair is not None and contract.adoption.pair != expected_pair:
            raise ManagedContractUnavailable("The implementation attempt's repository pair differs from its adoption")
        admitted_phase = authority()
        if admitted_phase is None:
            raise ManagedContractUnavailable("Implementation attempt ownership changed while reading its specification")
        # Direct local output can still have an invoking claim until publication returns.
        # Conversely a queued handoff is retained before its provider has started.
        dispatch = admitted_phase == "entry" if for_start is None else for_start
        self._require_family(repository, issue_number, adoption=contract.adoption.adoption_id, recovery=recovery, dispatch=dispatch, check_open=True)
        self.work.pin_implementation_attempt(contract.adoption, attempt_id, incarnation, require_existing=not dispatch or admitted_phase == "retained" or recovery)
        return contract

    def resolve_repair(self, repository: str, pr_number: int, captured_id: str) -> ManagedImplementationContract | None:
        """Check the captured adoption immediately before reusing a repair or entering its provider."""
        current = self.resolve_pr(repository, pr_number, require_managed=bool(captured_id))
        if current and current.adoption.adoption_id != captured_id:
            raise ManagedContractUnavailable("The retained repair does not identify the active adopted specification")
        return current

    def _confirm_claude_publication(self, ledger: WorkflowPrBindingRepository, binding: WorkflowPrBinding, pr: dict) -> WorkflowPrBinding:
        """Correlate native PR coordinates with the exact accepted Claude invocation."""
        from .issue_dispatch import DispatchOutcome

        _, adoption_id, incarnation, attempt = binding.publication_attempt.split(":", 3)
        repo, issue = binding.implementation_repository, binding.members[0]
        owner, name = repo.split("/", 1)
        identity = IssueAttemptIdentity(owner, name, issue, attempt)
        claim = self.dispatch_guard.inspect(identity, import_legacy=False)
        if not claim or claim.outcome != DispatchOutcome.REMOTE_ACCEPTED or claim.provider != "claude-routine" or claim.claim_incarnation != incarnation or not claim.provider_reference:
            raise ManagedContractUnavailable("The reserved Claude product branch lacks its accepted session receipt")
        contract = self.resolve_attempt(repo, issue, attempt, incarnation=incarnation, expected_adoption_id=adoption_id)
        pair = contract.adoption.pair
        product = pair.implementation
        base, head = pr["base"], pr["head"]
        if product.repository_id is not None and base["repo"].get("id") != product.repository_id:
            raise ManagedContractUnavailable("The native Claude product repository differs from the adopted target")
        if (binding.repository, binding.target_branch, binding.specification_repository, binding.specification_branch) != (product.canonical_name, implementation_branch(product, issue, guard=self.dispatch_guard, role=binding), pair.specification.canonical_name, pair.specification.target_branch):
            raise ManagedContractUnavailable("The reserved Claude product target differs from the adopted repository pair")
        _object_id(head.get("sha"))
        confirmed = ledger.confirm(binding.binding_id, pr["number"], repository=base["repo"]["full_name"], target_branch=base["ref"], head_repository=head["repo"]["full_name"], head_ref=head["ref"], implementation_adoption=adoption_id)
        if confirmed.disposition != WorkflowBindingDisposition.CONFIRMED or confirmed.binding is None:
            raise ManagedContractUnavailable(f"The Claude product PR role could not be confirmed: {confirmed.diagnostic}")
        self.work.retain_implementation_binding(confirmed.binding)
        return confirmed.binding

    @_checked()
    def product_role(self, repository: str, pr_number: int, *, require_managed: bool = False) -> WorkflowPrBinding | None:
        """Resolve a confirmed P role before any Issue-body or independent PR fallback."""
        ledger = self.ledger_for(repository)
        result = ledger.get_by_pr(pr_number)
        if result.disposition is WorkflowBindingDisposition.NOT_FOUND:
            if require_managed or self.work.retained_implementation_binding(repository, pr_number):
                raise ManagedContractUnavailable("The recorded implementation PR role is missing")
            from .codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository

            origin = CodexPrAttributionRepository(repository).get(pr_number)
            if origin.disposition in {AttributionDisposition.UNAVAILABLE, AttributionDisposition.CONFLICT}:
                raise ManagedContractUnavailable("Cannot resolve the recorded cloud publication origin")
            if origin.disposition is AttributionDisposition.VERIFIED:
                raise ManagedContractUnavailable("An Issue-origin cloud PR is missing its confirmed product role")
            pending = ledger.pending_publication_bindings()
            if pending:
                pr = self.github.get_pull_request_metadata_strict(repository, pr_number)
                base, head = pr.get("base") or {}, pr.get("head") or {}
                base_name, head_name = (base.get("repo") or {}).get("full_name"), (head.get("repo") or {}).get("full_name")
                base_ref, head_ref = base.get("ref"), head.get("ref")
                if pr.get("number") != pr_number or not isinstance(base_name, str) or not isinstance(head_name, str) or not all(isinstance(value, str) and value.strip() for value in (base_name, base_ref, head_name, head_ref)) or base_name.casefold() != repository.casefold():
                    raise ManagedContractUnavailable("Native product PR identity is missing or ambiguous")
                native = (base_ref, head_name.casefold(), head_ref)
                matching = [b for b in pending if (b.target_branch, b.head_repository.casefold(), b.head_ref) == native]
                if not matching:
                    for pending_role in pending:
                        if pending_role.head_repository.casefold() != head_name.casefold() or pending_role.head_ref != head_ref:
                            continue
                        if pending_role.publication_attempt.startswith("claude-routine:"):
                            raise ManagedContractUnavailable("The reserved Claude product branch targets a different base")
                        target = retained_destination(repository, pending_role.members[0], guard=self.dispatch_guard, role=pending_role)
                        if target and target.explicit:
                            raise ManagedContractUnavailable("The reserved product branch targets a different base")
                if matching:
                    if len(matching) == 1 and matching[0].publication_attempt.startswith("codex-cloud:"):
                        from .cloud_run import CloudRunRepository
                        from .codex_pr_attribution import resolve_codex_pr_origin

                        # Reuse this authoritative snapshot to recover only the
                        # admitted task's exact receipt and reserved native role.
                        origin = resolve_codex_pr_origin(repository, pr, CloudRunRepository(repository), CodexPrAttributionRepository(repository), github_client=self.github)
                        if origin.disposition is not AttributionDisposition.VERIFIED:
                            raise ManagedContractUnavailable(f"The pending Codex product PR role could not be confirmed: {origin.boundary}")
                        return self.product_role(repository, pr_number, require_managed=True)
                    if len(matching) != 1 or not matching[0].publication_attempt.startswith("claude-routine:"):
                        raise ManagedContractUnavailable("The native PR has a pending publication role")
                    return self._confirm_claude_publication(ledger, matching[0], pr)

            return None
        b = result.binding
        if result.disposition is not WorkflowBindingDisposition.CONFIRMED or b is None or b.state != "confirmed" or b.purpose != WorkflowPrPurpose.IMPLEMENTATION.value or b.pr_number != pr_number or len(b.members) != 1 or b.repository.casefold() != repository.casefold():
            raise ManagedContractUnavailable("A confirmed product implementation PR role is unavailable")
        self.work.retain_implementation_binding(b)
        return b

    def resolve_pr(self, repository: str, pr_number: int, *, require_managed: bool = False) -> ManagedImplementationContract | None:
        return self.resolve_pr_with_target(repository, pr_number, require_managed=require_managed)[0]

    @_checked()
    def resolve_pr_with_target(self, repository: str, pr_number: int, *, require_managed: bool = False) -> tuple[ManagedImplementationContract | None, dict | None]:
        """Retain the native PR observation already used to verify the implementation role."""
        b = self.product_role(repository, pr_number, require_managed=require_managed)
        if b is None:
            return None, None
        return self._resolve_product(repository, pr_number, b)

    @_checked()
    def cloud_ci_input(self, repository: str, pr_number: int, captured_id: str) -> tuple[ManagedImplementationContract, dict]:
        """Use the role's native identity read as the correction prompt input."""
        role = self.product_role(repository, pr_number, require_managed=True)
        if role is None:
            raise ManagedContractUnavailable("Cloud CI requires a confirmed implementation PR")
        contract, pr = self._resolve_product(repository, pr_number, role)
        if contract.adoption.adoption_id != captured_id:
            raise ManagedContractUnavailable("Cloud CI adoption changed")
        return contract, pr

    def _resolve_product(self, repository: str, pr_number: int, b: WorkflowPrBinding) -> tuple[ManagedImplementationContract, dict]:
        ledger = self.ledger_for(repository)
        contract = self.current(repository, b.members[0])
        pair = contract.adoption.pair
        if (b.repository, b.target_branch, b.implementation_repository, b.specification_repository, b.specification_branch) != (
            pair.implementation.canonical_name,
            implementation_branch(pair.implementation, b.members[0], guard=self.dispatch_guard, role=b),
            pair.implementation.canonical_name,
            pair.specification.canonical_name,
            pair.specification.target_branch,
        ):
            raise ManagedContractUnavailable("The implementation PR differs from the adopted repository pair")
        pr = self.github.get_pull_request_metadata_strict(b.repository, pr_number)
        base, head = pr["base"], pr["head"]
        if (
            pr.get("number") != pr_number
            or (base["repo"]["full_name"], base["ref"], head["repo"]["full_name"], head["ref"]) != (b.repository, b.target_branch, b.head_repository, b.head_ref)
            or pair.implementation.repository_id is not None
            and base["repo"].get("id") != pair.implementation.repository_id
        ):
            raise ManagedContractUnavailable("The observed implementation PR repository or target does not match its confirmed role")
        _object_id(head.get("sha"))
        again = ledger.get_by_pr(pr_number)
        active = self.work.work(repository, b.members[0])
        if again.disposition is not WorkflowBindingDisposition.CONFIRMED or again.binding != b or active.adopted != contract.adoption or active.terminal:
            raise ManagedContractUnavailable("The implementation role or its adoption changed during resolution")
        return ManagedImplementationContract(contract.adoption, contract.artifact, b), pr
