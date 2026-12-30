"""Author and review role-bound specification candidates before their adoption."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal

from .external_read_policy import ControllerPolicyError
from .managed_family import MANAGED_PUBLICATION_PREFIXES, FamilyBlocked, FamilyDeferred, ManagedFamilyAuthority, ManagedFamilyStore, OperatorAmendment
from .objective_evidence import ObjectiveAnchorStore, SubmittedIssueText, extract_objective
from .planning_pr_observer import PlanningPrObservation
from .specification_candidate_assessment import CandidateAssessment, CandidateInputTooLarge, CandidateIntent, CandidateTransportUnavailable, evaluate_candidate, review_amendment_delta
from .specification_candidate_checks import CandidateFeedback, candidate_feedback
from .specification_candidate_family import CandidateFamilyEvidence, family_evidence, selected_original_issues
from .specification_candidate_publication import AMENDMENT_MAX_BYTES, AmendmentEvidence, CandidateIdentityError, CandidateScopeError, SpecificationCandidatePublisher, amendment_evidence, matches_decision_commit
from .specification_candidate_state import CandidateFamilyReceipt, CandidateIdentity, CandidateStore, CandidateTicket, repair_option
from .specification_product_source import ProductSourceUnavailable
from .specification_repository import ResolvedSpecificationPair, SpecificationPairStore, specification_pair_identity
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrMemberIdentity, WorkflowPrPurpose

if TYPE_CHECKING:
    from .automation_engine import AutomationEngine
    from .specification_work_state import SpecOperation, WorkStateStore


_KEEP_SCOPE = "Keep the registered scope and exclude the unverified changes."


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class CandidateResult:
    status: str
    detail: str = ""
    binding: WorkflowPrBinding | None = None
    ticket: CandidateTicket | None = None
    options: tuple[str, ...] = ()
    request_id: str = ""


@dataclass(frozen=True)
class _Work:
    pair: ResolvedSpecificationPair
    members: tuple[WorkflowPrMemberIdentity, ...]
    intents: tuple[CandidateIntent, ...]
    submitted_issues: tuple[SubmittedIssueText, ...]
    changed_objectives: tuple[str, ...]
    family: CandidateFamilyEvidence | None = None

    def review_inputs(self) -> dict[str, object]:
        fields = asdict(self)
        if self.family is None:
            fields.pop("family")
        else:
            fields["family"] = self.family.review_scope()
        return fields


@dataclass(frozen=True)
class _Draft:
    work: _Work
    product_sha: str
    base_sha: str
    digest: str


@dataclass(frozen=True)
class _Review:
    work: _Work
    binding: WorkflowPrBinding
    observation: PlanningPrObservation
    base_sha: str
    documents: dict[int, str]
    invalid_contracts: tuple[str, ...]
    feedback: CandidateFeedback
    ticket: CandidateTicket
    amendment: AmendmentEvidence | None = None
    decision: dict[str, str | int] | None = None


@dataclass(frozen=True)
class PublishedPass:
    """In-flight reviewer response. Only the post-publication read can turn it into a passing ticket."""

    review: _Review
    finding_id: int
    body: str
    detail: str
    receipt: CandidateFamilyReceipt


class SpecificationCandidateService:
    """A transitional production entry point. Adoption consumes its fresh, qualified ticket."""

    def __init__(
        self,
        implementation_repository: str,
        product_client: GitHubClient,
        planning_client: GitHubClient,
        product_checkout: Path,
        specification_checkout: Path,
        *,
        pair_store: SpecificationPairStore | None = None,
        state: CandidateStore | None = None,
        prompt_runner: Callable[[str], str] | None = None,
        family_authority: ManagedFamilyAuthority | None = None,
        work_store: WorkStateStore | None = None,
    ) -> None:
        self.repository = implementation_repository
        self.product = product_client
        self.planning = planning_client
        self.product_checkout = product_checkout
        self.specification_checkout = specification_checkout
        self.pairs = pair_store or SpecificationPairStore()
        self.state = state or CandidateStore()
        self.publisher = SpecificationCandidatePublisher(self.planning)
        self.anchors = ObjectiveAnchorStore(self.repository)
        self.prompt_runner = prompt_runner
        self._amendment_cache: tuple[tuple[object, ...], AmendmentEvidence] | None = None
        self.family_authority = family_authority or ManagedFamilyAuthority(product_client, store=ManagedFamilyStore(work_store), pairs=self.pairs)

    def _work(self, numbers: tuple[int, ...], attempt: str, *, registering: bool = False, amendment: OperatorAmendment | None = None, before_publication: CandidateFamilyEvidence | None = None, require_open: bool = False) -> _Work:
        if not numbers or tuple(sorted(set(numbers))) != numbers or any(type(n) is not int or n <= 0 for n in numbers):
            raise ValueError("Specify sorted, unique positive implementation Issue numbers")
        pair = self.pairs.read(self.repository, numbers[0], attempt)
        if pair is None or pair.implementation.canonical_name != self.repository:
            if attempt.startswith(MANAGED_PUBLICATION_PREFIXES) or self.family_authority.store.for_issue(self.repository, numbers[0]):
                raise FamilyDeferred("The managed publication has no verifiable implementation/specification pair")
            raise ValueError("The implementation Issue has no recorded repository pair")
        family = family_evidence(self.family_authority, self.repository, numbers, attempt, pair, self.publisher, self.specification_checkout, registering=registering, amendment=amendment, before_publication=before_publication, require_open=require_open)
        if family:
            if any(self.pairs.read(self.repository, n, attempt, pair.implementation.repository_id) != pair for n in numbers):
                raise FamilyBlocked("The recorded specification pair differs among the selected members")
            parent_number = family.parent.issue if family.children else None
            original_issues = selected_original_issues(family)
            original_intents = tuple(CandidateIntent(source.issue_number, extract_objective(source.body).text or "", source.source_identity) for source in original_issues)
            return _Work(pair, tuple(WorkflowPrMemberIdentity(self.repository, n, parent_number) for n in numbers), original_intents, original_issues, (), family)
        members, intents, sources, changes = [], [], [], []
        for number in numbers:
            if self.pairs.read(self.repository, number, attempt) != pair:
                raise ValueError("All candidate members must share the recorded repository pair")
            payload = self.product.get_issue_dispatch_snapshot_strict(self.repository, number)
            if payload.get("number") != number or payload.get("state") != "open" or "pull_request" in payload or not isinstance(payload.get("body"), str):
                raise ValueError(f"The current open Issue snapshot is unavailable for #{number}")
            anchor = self.anchors.require_confirmed_submission(number, payload["body"])
            if not anchor.original_text:
                raise ValueError(f"Confirm the original Objective for #{number} before drafting")
            source_text = self.anchors.submitted_text(number, anchor.source_identity)
            issue_id = payload.get("id")
            if type(issue_id) is not int or source_text is None or not source_text.matches(self.repository, number, issue_id, anchor.source_identity, anchor.original_text):
                raise FamilyDeferred(f"Complete original submitted Issue text is unavailable for {self.repository}#{number} at {anchor.source_identity}")
            sources.append(source_text)
            if anchor.current.status != "PRESENT" or anchor.current.text != anchor.original_text:
                changes.append(f"#{number}: confirmed Objective {anchor.original_text!r}; current Issue Objective {anchor.current.text!r}")
            parent = self.product.get_parent_issue_number_strict(self.repository, number) if len(numbers) > 1 else None
            members.append(WorkflowPrMemberIdentity(self.repository, number, parent))
            intents.append(CandidateIntent(number, anchor.original_text, anchor.source_identity))
        if len(numbers) > 1 and (parent is None or any(member.family_issue != parent for member in members)):
            raise ValueError("Grouped specifications require Issues from the same verified tracking family")
        return _Work(pair, tuple(members), tuple(intents), tuple(sources), tuple(changes))

    @staticmethod
    def _branch_sha(client: GitHubClient, repository: str, branch: str) -> str:
        api = client.api_for(repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
        owner, name = repository.split("/")
        ref = api.git.get_ref(owner, name, "heads/" + branch)
        if ref.get("ref") != "refs/heads/" + branch or ref["object"]["type"] != "commit":
            raise ValueError("GitHub returned a different target branch")
        return ref["object"]["sha"]

    def _draft_inputs(self, numbers: tuple[int, ...], attempt: str) -> _Draft:
        work = self._work(numbers, attempt, registering=attempt.startswith(MANAGED_PUBLICATION_PREFIXES), require_open=attempt.startswith("operator-amendment-"))
        pair_id = specification_pair_identity(work.pair)
        source = self.state.source(pair_id, attempt)
        if source is None:
            sha = self._branch_sha(self.product, self.repository, work.pair.implementation.target_branch)
            self.state.bind_source(pair_id, attempt, numbers, sha)
        else:
            known, sha = source
            if known != numbers:
                raise ValueError("Publication attempt has a different member set")
        target = work.pair.specification
        base_sha = self._branch_sha(self.planning, target.canonical_name, target.target_branch)
        return _Draft(work, sha, base_sha, _digest((work.review_inputs(), sha, base_sha)))

    def validate_amendment(self, amendment: OperatorAmendment, document: str) -> None:
        from .specification_artifact import SpecificationArtifactFailure, SpecificationArtifactReference, read_specification_artifact
        from .specification_candidate_assessment import _document_findings
        from .specification_candidate_publication import _checkout_objects

        revision = amendment.revision
        work = self._work((revision.issue_number,), amendment.attempt, registering=True, require_open=True, amendment=amendment)
        if work.pair != revision.pair or work.changed_objectives:
            raise FamilyBlocked("Recorded pair or Objective changed")
        target = work.pair.specification.canonical_name
        _checkout_objects(self.specification_checkout, target, revision.commit, github=self.planning)
        reference = SpecificationArtifactReference(self.repository, revision.specification_repository, revision.issue_number, revision.commit, revision.path)
        original = read_specification_artifact(self.specification_checkout, target, reference)
        if isinstance(original, SpecificationArtifactFailure):
            raise FamilyDeferred(original.detail)
        if "\x00" in document:
            raise FamilyBlocked("Binary data in amendment document")
        if max(len(document.encode()), len(original.text.encode())) > AMENDMENT_MAX_BYTES:
            raise FamilyBlocked("Amendment document exceeds 96 KiB")
        if original.text == document:
            raise FamilyBlocked("Amendment is unchanged")
        findings = _document_findings(work.intents[0], document, original.text)
        if findings:
            raise FamilyBlocked(" ".join(findings))

    def register_formal_change(self, state: WorkStateStore, numbers: tuple[int, ...], attempt: str, expected: dict[int, int], *, amendment: OperatorAmendment | None = None) -> SpecOperation:
        """Register an explicit controller/owner change request before publication.

        A native PR, label or branch update does not invoke this operation.
        The returned operation is durable even if no S branch exists yet.
        """
        work = self._work(numbers, attempt, registering=True, amendment=amendment, require_open=amendment is not None)
        return state.register_intent(
            work.pair,
            numbers,
            attempt,
            expected,
            lambda: self.publisher.reserve(work.pair, work.members, attempt, preview=True),
            lambda binding_id: self.publisher.reserve(work.pair, work.members, attempt, binding_id=binding_id),
            amendment=amendment,
        )

    def author_registered(self, state: WorkStateStore, binding_id: str, *, amendment: str | None = None) -> CandidateResult:
        """Resume only an explicitly ordered creation intent, using its recorded attempt."""
        operation = state.specification(binding_id)
        if operation is None or operation.binding.implementation_repository != self.repository:
            return CandidateResult("deferred", "Unknown specification work registration")
        if operation.state == "preparing":
            return CandidateResult("deferred", "Finish the durable specification registration before publishing its candidate")
        binding = operation.binding

        def active_generations() -> dict[int, int]:
            from .specification_work_state import WorkConflict

            if binding.publication_attempt.startswith(MANAGED_PUBLICATION_PREFIXES):
                store = self.family_authority.store
                record = store.by_attempt(self.repository, binding.publication_attempt)
                if not record or store.closed_revision(record[0]):
                    raise WorkConflict("Publication requires a current open submission")
                store.require_current(record[0])
            generations = {}
            for number in binding.members:
                member = state.work(self.repository, number)
                if member.hold != binding_id or member.terminal is not None:
                    raise WorkConflict("The registered specification request is no longer active")
                generations[number] = member.generation
            return generations

        generations = active_generations()
        result = self.author(binding.members, binding.publication_attempt, authorize_publication=active_generations, amendment=amendment)
        if result.status == "submitted" and result.binding is not None:
            if result.binding.binding_id != binding_id:
                raise ValueError("Native specification publication belongs to another registered change")
            state.register(result.binding, operation.pair, generations)
        return result

    def author(self, numbers: tuple[int, ...], attempt: str, *, authorize_publication: Callable[[], object] | None = None, amendment: str | None = None) -> CandidateResult:
        """Draft against the confirmed intent and pinned P source, then publish in S."""
        if attempt.startswith("operator-amendment-"):
            if amendment is None or authorize_publication is None or not attempt.endswith("-" + _digest(amendment)):
                raise ValueError("Resume with the registered amendment document")
        elif amendment is not None:
            raise ValueError("Amendment requires a registered operator request")
        try:
            draft = self._draft_inputs(numbers, attempt)
        except FamilyBlocked as exc:
            return CandidateResult("blocked", str(exc))
        except FamilyDeferred as exc:
            return CandidateResult("deferred", str(exc))
        except ValueError as exc:
            return CandidateResult("decision_required", str(exc))
        work = draft.work
        pair_id = specification_pair_identity(work.pair)
        target = work.pair.specification
        ledger = WorkflowPrBindingRepository(target.canonical_name)
        active = ledger.get_active(numbers[0], WorkflowPrPurpose.SPECIFICATION, implementation_repository=self.repository)
        if active.binding:
            binding = active.binding
            if binding.members != numbers or binding.publication_attempt != attempt:
                return CandidateResult("deferred", "A different specification publication already owns this work")
            if authorize_publication is not None:
                authorize_publication()
            recovered = self.publisher.reconcile(
                binding, work.pair, draft.product_sha, self.specification_checkout, authorize=authorize_publication, expected_documents={numbers[0]: amendment} if amendment is not None else None, pin_initial=self.state.bind_amendment if amendment is not None else None
            )
            if recovered:
                return CandidateResult("submitted", binding=recovered)
        if active.disposition not in {WorkflowBindingDisposition.NOT_FOUND, WorkflowBindingDisposition.RESERVED}:
            return CandidateResult("deferred", active.diagnostic)
        if amendment is not None:
            assert authorize_publication is not None
            authorize_publication()
            bound = self.publisher.publish(work.pair, work.members, attempt, draft.product_sha, {numbers[0]: amendment}, draft.base_sha, authorize=authorize_publication, pin_initial=self.state.bind_amendment)
            return CandidateResult("submitted", binding=bound)
        selected = self.state.draft_choice(pair_id, attempt, draft.digest)
        pending = self.state.pending_draft(pair_id, attempt, draft.digest)
        if selected is None and pending is not None:
            request, details, alternatives = pending
            return CandidateResult("decision_required", details, options=alternatives, request_id=request)
        retain = "Keep the confirmed Objective and draft only its existing scope."
        preflight = "Request an Objective scope preflight before drafting the changed behavior."
        if work.changed_objectives and (not selected or selected.option != retain):
            details = "\n".join(work.changed_objectives)
            options: tuple[str, ...] = (retain, preflight)
            request = self.state.offer_draft_choice(pair_id, attempt, draft.digest, details, options)
            return CandidateResult("decision_required", details, options=options, request_id=request)
        if authorize_publication is not None:
            authorize_publication()
        try:
            assessment = evaluate_candidate(
                operation="draft",
                submitted_issues=work.submitted_issues,
                source_checkout=self.product_checkout,
                product_client=self.product,
                implementation_repository=self.repository,
                source_revision=draft.product_sha,
                specification_repository=target.canonical_name,
                candidate_head=None,
                intents=work.intents,
                family=work.family,
                documents={},
                selection=selected.option if selected else None,
                prompt_runner=self.prompt_runner,
            )
        except (ControllerPolicyError, CandidateInputTooLarge, ProductSourceUnavailable) as exc:
            return CandidateResult("deferred", str(exc))
        try:
            current = self._draft_inputs(numbers, attempt)
        except (FamilyBlocked, FamilyDeferred) as exc:
            return CandidateResult("deferred", str(exc))
        if current != draft or self.state.draft_choice(pair_id, attempt, draft.digest) != selected:
            return CandidateResult("deferred", "Draft inputs changed during technical preflight")
        pending = self.state.pending_draft(pair_id, attempt, draft.digest)
        if selected is None and pending is not None:
            request, details, alternatives = pending
            return CandidateResult("decision_required", details, options=alternatives, request_id=request)
        if assessment.status == "decision":
            options = tuple(f"{item.label} — {item.consequence}" for item in assessment.choices)
            details = "\n".join(assessment.findings)
            request = self.state.offer_draft_choice(pair_id, attempt, draft.digest, details, options)
            return CandidateResult("decision_required", details, options=options, request_id=request)
        if assessment.status != "written":
            raise ValueError("Draft assessment did not supply reviewed member documents")
        if authorize_publication is not None:
            authorize_publication()
        bound = self.publisher.publish(work.pair, work.members, attempt, draft.product_sha, assessment.documents, draft.base_sha, authorize=authorize_publication)
        return CandidateResult("submitted", binding=bound)

    def choose_draft(self, numbers: tuple[int, ...], attempt: str, request_id: str, option: str, owner_source: str) -> bool:
        """Apply an explicit owner reply supplied by authenticated intake."""
        draft = self._draft_inputs(numbers, attempt)
        return self.state.choose_draft(request_id, draft.digest, option, owner_source)

    def _amendment(self, binding: WorkflowPrBinding, pair: ResolvedSpecificationPair, base: str, head: str, source: str) -> AmendmentEvidence | None:
        attempt = binding.publication_attempt
        if not attempt.startswith("operator-amendment-"):
            return None
        if not re.fullmatch(r"operator-amendment-(?:[0-9a-f]{64}-){2}[0-9a-f]{64}", attempt) or len(binding.members) != 1:
            raise FamilyBlocked("Invalid operator amendment identity")
        store = self.family_authority.store.work
        operation = store.specification(binding.binding_id)
        if not operation or operation.binding != binding or operation.pair != pair or operation.state not in {"registered", "authorized"}:
            raise FamilyBlocked("Missing or mismatched formal amendment registration")
        issue = binding.members[0]
        member = store.work(self.repository, issue)
        old = member.adopted
        if member.hold != binding.binding_id or member.terminal or member.reservation or not old or old.pair != pair:
            raise FamilyBlocked("Amendment no longer holds its adopted baseline")
        prior = store.specification(old.adoption_id)
        if not prior or prior.state != "adopted" or prior.pair != pair or prior.result_sha != old.commit or issue not in prior.member_digests:
            raise FamilyDeferred("Missing prior adoption evidence for amendment")
        key = (binding, old, prior.member_digests[issue], base, head, source)
        if self._amendment_cache and self._amendment_cache[0] == key:
            return self._amendment_cache[1]
        try:
            evidence = amendment_evidence(binding, self.specification_checkout, base, head, source, old.adoption_id, old.commit, prior.member_digests[issue])
        except (ValueError, KeyError, subprocess.CalledProcessError) as exc:
            raise FamilyDeferred(f"Cannot prove the registered amendment: {exc}") from exc
        if not attempt.endswith("-" + _digest(evidence.approved_document)):
            raise FamilyBlocked("Initial amendment differs from the registered document digest")
        try:
            # Recover pre-pin registrations only after the full original publication proof.
            self.state.bind_amendment(binding.binding_id, evidence.initial_commit)
        except ValueError as exc:
            raise FamilyBlocked(str(exc)) from exc
        self._amendment_cache = key, evidence
        return evidence

    def _review(self, engine: AutomationEngine, observation: PlanningPrObservation, *, published: PublishedPass | None = None, require_open: bool = False) -> _Review:
        if observation not in engine.current_planning_pr_observations(self.repository, "specification"):
            raise ValueError("Specification PR occurrence is no longer current")
        if observation.role != "specification" or observation.implementation_repository != self.repository or observation.state != "open" or observation.merged:
            raise ValueError("Specification PR is no longer open for this implementation repository")
        record = WorkflowPrBindingRepository(observation.repository).get_by_pr(observation.pr_number)
        binding = record.binding
        if record.disposition is not WorkflowBindingDisposition.CONFIRMED or not binding or binding.binding_id != observation.binding_id or binding.purpose != observation.role:
            raise ValueError("No confirmed specification role for the observed PR")
        work = self._work(binding.members, binding.publication_attempt, before_publication=published.review.work.family if published else None, require_open=require_open)
        if work.family and work.family.unconfirmed_siblings:
            raise FamilyDeferred(f"Awaiting a qualified specification PR for siblings {work.family.unconfirmed_siblings}")
        target = work.pair.specification
        if len(binding.members) > 1 and tuple((item.issue_number, item.family_issue) for item in work.members) != binding.member_family_issues:
            raise ValueError("Current tracking family differs from the recorded specification member identities")
        if (target.canonical_name, target.target_branch, binding.head_repository, binding.head_ref) != (observation.base_repository, observation.base_branch, observation.head_repository, observation.head_ref) or binding.repository != target.canonical_name:
            raise ValueError("The observed specification PR does not target its recorded repository and branch")
        pair_id = specification_pair_identity(work.pair)
        pinned = self.state.source(pair_id, binding.publication_attempt)
        if not pinned or pinned[0] != binding.members:
            raise ValueError("Missing identified implementation source for the specification publication")
        if work.family:
            snapshot = self.publisher.snapshot(binding, self.specification_checkout, observation.head_sha, repository_id=target.repository_id)
        else:
            snapshot = self.publisher.snapshot(binding, self.specification_checkout, observation.head_sha)
        documents = snapshot.documents
        amendment = self._amendment(binding, work.pair, snapshot.base_sha, observation.head_sha, pinned[1])
        human_reviews = tuple(item for item in observation.reviews if not self.publisher.is_own_finding(binding, item))
        feedback = candidate_feedback(self.planning, replace(observation, reviews=human_reviews))
        digest = _digest((work.review_inputs(), snapshot.base_sha, snapshot.changed_paths, documents, asdict(feedback)))
        if amendment:
            # A saved first-draft-only verdict must not settle this review protocol.
            digest = _digest(("amendment-scope-v2", digest, asdict(amendment)))
        identity = CandidateIdentity(
            binding.binding_id,
            pair_id,
            binding.repository,
            observation.pr_number,
            observation.head_sha,
            pinned[1],
            observation.revision,
            observation.delivery_id,
            tuple((intent.issue_number, intent.objective, intent.source_identity) for intent in work.intents),
            digest,
            work.family.digest() if work.family else "",
            self._source_digest(work.submitted_issues, (amendment.publication_attempt, amendment.adoption_id, amendment.adopted_commit) if amendment else None),
        )
        decision = None
        if amendment:
            scope = self._decision_scope(binding, amendment, identity)
            # Reconcile before observe() supersedes the selected parent. The
            # snapshot has already verified the live PR and exact native head.
            intent = self.state.pending_decision_publication(binding.binding_id, scope)
            if intent:
                selected, tree, request_id = intent
                parent = selected.identity.head_sha
                if parent != identity.head_sha and matches_decision_commit(self.specification_checkout, binding, identity.product_sha, documents, identity.head_sha, parent, tree, request_id):
                    self.state.confirm_decision_publication(selected, documents[amendment.issue], scope, identity.head_sha)
            decision = self.state.published_decision(scope, identity.head_sha, documents[amendment.issue])
            if decision:
                identity = replace(identity, inputs_digest=_digest((digest, decision)))
        return _Review(work, binding, observation, snapshot.base_sha, documents, snapshot.invalid_contracts, feedback, self.state.observe(identity, predecessor=published.review.ticket if published else None), amendment, decision)

    @staticmethod
    def _decision_scope(binding: WorkflowPrBinding, amendment: AmendmentEvidence, identity: CandidateIdentity) -> str:
        # The observation, feedback and head change on publication. The registered
        # destination, immutable source and approved amendment must stay fixed.
        # Product-only provenance must not change a planning decision's persisted scope.
        planning = asdict(binding)
        planning.pop("implementation_adoption")
        return _digest((planning, asdict(amendment), identity.pair_identity, identity.product_sha, identity.members, identity.submitted_issues_digest))

    @staticmethod
    def _source_digest(sources: tuple[SubmittedIssueText, ...], amendment: tuple[str, str, str] | None) -> str:
        original = tuple(asdict(source) for source in sources)
        return _digest((original, amendment)) if amendment else _digest(original)

    def confirm_review_sources(self, binding: WorkflowPrBinding, pair: ResolvedSpecificationPair, ticket: CandidateTicket) -> None:
        """Verify the reviewed original Issue and family evidence after native merge."""
        if not ticket.identity.submitted_issues_digest:
            raise FamilyDeferred("The passing review predates complete original Issue evidence")
        family = family_evidence(self.family_authority, self.repository, binding.members, binding.publication_attempt, pair, self.publisher, self.specification_checkout)
        if (family.digest() if family else "") != ticket.identity.family_digest or family and not self.state.family_pass_survives(ticket):
            raise FamilyBlocked("The reviewed family decomposition or sibling contracts changed before adoption")
        if family:
            sources = selected_original_issues(family)
        else:
            retained = []
            for number, objective, identity in ticket.identity.members:
                source = self.anchors.submitted_text(number, identity)
                if source is None or not source.matches(self.repository, number, source.native_issue_id, identity, objective):
                    raise FamilyDeferred(f"Reviewed original submitted Issue text is unavailable for {self.repository}#{number}")
                retained.append(source)
            sources = tuple(retained)
        amendment = None
        if binding.publication_attempt.startswith("operator-amendment-"):
            member = self.family_authority.store.work.work(self.repository, binding.members[0])
            if not member.adopted or member.hold != binding.binding_id:
                raise FamilyDeferred("Missing prior adoption for amendment integration")
            amendment = (binding.publication_attempt, member.adopted.adoption_id, member.adopted.commit)
        if self._source_digest(sources, amendment) != ticket.identity.submitted_issues_digest:
            raise FamilyDeferred("The complete original Issue evidence differs from the passing review")

    async def _refresh(self, engine: AutomationEngine, binding_id: str, *, published: PublishedPass | None = None, require_open: bool = False) -> _Review:
        fresh = await engine._reconcile_registered_planning_prs(self.repository, binding_id=binding_id)
        if fresh is None:
            self.state.invalidate(binding_id)
            raise ValueError("The registered specification PR is unavailable for a current decision")
        try:
            review = await asyncio.to_thread(self._review, engine, fresh, published=published, require_open=require_open)
            if engine.is_draining or fresh not in engine.current_planning_pr_observations(self.repository, "specification"):
                raise ValueError("The specification observation was withdrawn during verification")
            return review
        except (FamilyBlocked, FamilyDeferred, CandidateIdentityError) as exc:
            self.state.invalidate(binding_id, family_conflict=not isinstance(exc, FamilyDeferred))
            raise

    async def ready_for_adoption(self, engine: AutomationEngine, ticket: CandidateTicket, *, expected_base: str | None = None) -> bool:
        """Return readiness only with a successful fresh read of the exact reviewed occurrence."""
        try:
            current = await self._refresh(engine, ticket.identity.binding_id, require_open=True)
            return (expected_base is None or current.base_sha == expected_base) and current.ticket == ticket and self.state.ready(ticket)
        except (OSError, RuntimeError, ValueError):
            return False

    async def choose(self, engine: AutomationEngine, ticket: CandidateTicket, option: str, owner_source: str) -> bool:
        fresh = await self._refresh(engine, ticket.identity.binding_id)
        return fresh.ticket == ticket and self.state.choose(ticket, option, owner_source)

    def _evaluate(self, operation: Literal["review", "repair"], review: _Review, findings: tuple[str, ...], selection: str | None) -> CandidateAssessment:
        previous = {review.amendment.issue: review.amendment.adopted_document} if review.amendment else self.publisher.previous_documents(review.binding, self.specification_checkout, review.observation.head_sha)
        prior_choices = tuple(
            f"Prior owner selection at specification commit {entry.ticket.identity.head_sha} " f"({entry.choice.source_identity}): {entry.choice.option}. Independently assess the current revision."
            for entry in self.state.history(review.binding.binding_id)
            if entry.choice and not entry.choice.is_repair_approval and entry.ticket.identity.members == review.ticket.identity.members and entry.ticket.identity.head_sha != review.observation.head_sha
        )
        history = self.state.history(review.binding.binding_id)
        last = history[-1] if history else None
        prior_findings = (f"Prior unresolved owner decision at {last.ticket.identity.head_sha}: {last.findings}",) if last and last.status == "choice" and last.ticket.identity.members == review.ticket.identity.members and last.ticket.identity.head_sha != review.observation.head_sha else ()
        return evaluate_candidate(
            operation=operation,
            source_checkout=self.product_checkout,
            product_client=self.product,
            implementation_repository=self.repository,
            source_revision=review.ticket.identity.product_sha,
            specification_repository=review.observation.repository,
            candidate_head=review.observation.head_sha,
            intents=review.work.intents,
            submitted_issues=review.work.submitted_issues,
            family=review.work.family,
            documents=review.documents,
            previous_documents=previous,
            amendment=review.amendment,
            authenticated_decision=review.decision,
            findings=(*findings, *dict.fromkeys(prior_choices), *prior_findings),
            selection=selection,
            prompt_runner=self.prompt_runner,
        )

    @staticmethod
    def _repair_digest(review: _Review, documents: dict[int, str]) -> str:
        identity = review.ticket.identity
        return _digest((identity.binding_id, identity.head_sha, identity.product_sha, identity.inputs_digest, identity.submitted_issues_digest, documents))

    async def _publish_repair(self, engine: AutomationEngine, review: _Review) -> CandidateResult:
        current = await self._refresh(engine, review.binding.binding_id)
        if current.ticket != review.ticket:
            return CandidateResult("deferred", "The repair's reviewed inputs are no longer current")
        pending = self.state.pending_repair(current.ticket)
        if pending is None:
            return CandidateResult("deferred", "The repair publication payload is unavailable")
        detail, documents = pending
        if current.amendment and (set(documents) != {current.amendment.issue} or len(documents[current.amendment.issue].encode()) > AMENDMENT_MAX_BYTES):
            return CandidateResult("blocked", "Invalid amendment repair member or size")

        def scope_authorized() -> bool:
            if not current.amendment or self.state.reviewed_repair(current.ticket, self._repair_digest(current, documents)):
                return True
            return self.state.approved_repair(current.ticket, documents[current.amendment.issue])

        if not scope_authorized():
            return CandidateResult("blocked", "Unverified amendment repair requires an explicit owner decision", current.binding, current.ticket)

        def authorize_repair() -> None:
            # Recheck local authority inside the publication lock, including
            # immediately before the expected-head write.
            evidence = self._amendment(current.binding, current.work.pair, current.base_sha, current.observation.head_sha, current.ticket.identity.product_sha)
            if evidence != current.amendment or self.state.pending_repair(current.ticket) != pending or not scope_authorized():
                raise FamilyBlocked("Amendment repair was superseded before publication")

        def prepare_decision(tree: str, sending: bool) -> str:
            assert current.amendment is not None
            scope = self._decision_scope(current.binding, current.amendment, current.ticket.identity)
            return self.state.prepare_decision_publication(current.ticket, documents[current.amendment.issue], scope, tree, sending)

        def confirm_decision(successor: str) -> None:
            assert current.amendment is not None
            scope = self._decision_scope(current.binding, current.amendment, current.ticket.identity)
            self.state.confirm_decision_publication(current.ticket, documents[current.amendment.issue], scope, successor)

        selected = current.amendment and self.state.approved_repair(current.ticket, documents[current.amendment.issue])
        bound = await asyncio.to_thread(
            self.publisher.publish,
            current.work.pair,
            current.work.members,
            current.binding.publication_attempt,
            current.ticket.identity.product_sha,
            documents,
            current.observation.head_sha,
            authorize=authorize_repair if current.amendment else None,
            on_confirmed=confirm_decision if selected else None,
            prepare_decision=prepare_decision if selected else None,
        )
        return CandidateResult("repaired", detail, bound)

    async def assess(self, engine: AutomationEngine, observation: PlanningPrObservation) -> CandidateResult:
        """Assess one registered handoff independently of native merge."""
        result = await self._assess(engine, observation, inline_merge=False)
        assert isinstance(result, CandidateResult)
        return result

    async def assess_for_merge(self, engine: AutomationEngine, observation: PlanningPrObservation) -> CandidateResult | PublishedPass:
        """Let the reserved sender complete the final read of a freshly published pass."""
        return await self._assess(engine, observation, inline_merge=True)

    async def confirm_published(self, engine: AutomationEngine, published: PublishedPass) -> _Review:
        """Bind only this publisher's authenticated finding to the exact reviewed inputs."""
        prior = published.review
        fresh = await self._refresh(engine, prior.binding.binding_id, published=published, require_open=True)
        seen = fresh.observation
        matching = tuple(item for item in seen.reviews if item.get("id") == published.finding_id)
        expected_body = self.publisher.findings_body(prior.binding, seen.head_sha, published.body)
        if len(matching) != 1 or matching[0].get("commit_id") != seen.head_sha or matching[0].get("state") != "COMMENTED" or matching[0].get("body") != expected_body or not await asyncio.to_thread(self.publisher.is_own_finding, prior.binding, matching[0]):
            raise ValueError("The published review is not confirmed on the reviewed head")
        original = prior.observation
        remaining = tuple(item for item in seen.reviews if item.get("id") != published.finding_id)
        if fresh.ticket != prior.ticket and (seen.reviews == original.reviews or remaining != original.reviews):
            raise ValueError("Other reviews changed while publishing the passing review")
        expected = replace(prior.ticket.identity, observation_revision=seen.revision, delivery_id=seen.delivery_id)
        if fresh.binding != prior.binding or fresh.ticket.identity != expected or seen.checks != original.checks or seen.conversation != original.conversation or fresh.invalid_contracts:
            raise ValueError("Candidate inputs changed during findings publication")
        if seen not in engine.current_planning_pr_observations(self.repository, "specification"):
            raise ValueError("Review publication was superseded during verification")
        if not self.state.record(fresh.ticket, "ready", published.detail, family=published.receipt):
            raise ValueError("A different assessment already settled this occurrence")
        return fresh

    async def _assess(self, engine: AutomationEngine, observation: PlanningPrObservation, *, inline_merge: bool) -> CandidateResult | PublishedPass:
        try:
            review = await asyncio.to_thread(self._review, engine, observation)
        except (FamilyBlocked, FamilyDeferred, CandidateIdentityError) as exc:
            self.state.invalidate(observation.binding_id, family_conflict=not isinstance(exc, FamilyDeferred))
            return CandidateResult("deferred" if isinstance(exc, FamilyDeferred) else "blocked", str(exc))
        except CandidateScopeError as exc:
            self.state.invalidate(observation.binding_id)
            binding = WorkflowPrBindingRepository(observation.repository).get_by_pr(observation.pr_number).binding
            if binding and binding.binding_id == observation.binding_id:
                await asyncio.to_thread(self.publisher.publish_findings, binding, observation.head_sha, str(exc))
            return CandidateResult("blocked", str(exc), binding)
        except ValueError as exc:
            return CandidateResult("decision_required", str(exc))
        ticket = review.ticket
        if self.state.ready(ticket):
            if await self.ready_for_adoption(engine, ticket):
                return CandidateResult("ready", binding=review.binding, ticket=ticket)
            return CandidateResult("deferred", "Candidate is no longer current")
        stored = self.state.status(ticket)
        if stored == "repair":
            return await self._publish_repair(engine, review)
        if stored in {"choice", "blocked"}:
            prior = self.state.history(review.binding.binding_id)[-1]
            if prior.ticket == ticket:
                return CandidateResult("decision_required" if stored == "choice" else "blocked", prior.findings, review.binding, ticket, prior.options)
        history = self.state.history(review.binding.binding_id)
        if history and stored is None:
            prior = history[-1]
            if (
                prior.status == "choice"
                and self.state.repair_proposal(prior.ticket) is None
                and prior.ticket.identity.head_sha == ticket.identity.head_sha
                and prior.ticket.identity.members == ticket.identity.members
                and prior.ticket.identity.product_sha == ticket.identity.product_sha
                and prior.ticket.identity.family_digest == ticket.identity.family_digest
                and prior.ticket.identity.submitted_issues_digest == ticket.identity.submitted_issues_digest
            ):
                if self.state.record(ticket, "choice", prior.findings, options=prior.options, family=self.state.family_receipt(prior.ticket)):
                    return CandidateResult("decision_required", prior.findings, review.binding, ticket, prior.options)
        work, feedback = review.work, review.feedback
        choice = self.state.choice(ticket)
        selected = choice.option if choice else None
        options: tuple[str, ...] = ()
        repair: CandidateAssessment | None = None
        proposal = None
        scope_review = None
        family_receipt = None
        retain = "Keep the originally confirmed Objective for this candidate."
        preflight = "Request fresh Objective scope preflight for the changed behavior."
        if work.changed_objectives and selected != retain:
            if selected == preflight:
                return CandidateResult("decision_required", "Use the Issue Objective preflight and confirmation intake to establish the new scope.", review.binding, ticket)
            status, findings, options = "decision", work.changed_objectives, (retain, preflight)
        else:
            try:
                result = await asyncio.to_thread(self._evaluate, "review", review, review.invalid_contracts + feedback.blockers + feedback.comments, selected)
            except (ControllerPolicyError, CandidateInputTooLarge, CandidateTransportUnavailable, ProductSourceUnavailable) as exc:
                return CandidateResult("deferred", str(exc), review.binding, ticket)
            except ValueError as exc:
                if not work.family:
                    raise
                return CandidateResult("deferred", str(exc), review.binding, ticket)
            if work.family:
                family_receipt = work.family.receipt(asdict(result.family_review) if result.family_review else {})
            status, findings = str(result.status), result.findings
            if status == "ready" and review.invalid_contracts:
                status, findings = "repair", review.invalid_contracts
            if status == "repair":
                try:
                    repair = await asyncio.to_thread(self._evaluate, "repair", review, findings, selected)
                except (ControllerPolicyError, CandidateInputTooLarge, ProductSourceUnavailable) as exc:
                    return CandidateResult("deferred", str(exc), review.binding, ticket)
                if repair.status == "blocked":
                    status, findings = "blocked", (*repair.findings, *findings)
                if repair.status == "decision":
                    result = repair
                    status, findings = "decision", result.findings
            options = tuple(f"{item.label} — {item.consequence}" for item in result.choices)
        if status == "repair" and repair and repair.status == "written" and review.amendment:
            amendment = review.amendment
            document = repair.documents[amendment.issue]
            if len(document.encode()) > AMENDMENT_MAX_BYTES:
                return CandidateResult("blocked", "Invalid amendment repair size", review.binding, ticket)
            digest = self._repair_digest(review, repair.documents)
            constraints = tuple(entry.choice.option for entry in history if entry.choice and entry.choice.option != _KEEP_SCOPE)
            evidence = await asyncio.to_thread(review_amendment_delta, amendment, work.submitted_issues[0], review.documents[amendment.issue], document, observation.head_sha, digest, self.prompt_runner, constraints, review.decision)
            if evidence:
                scope_review = (digest, evidence)
            else:
                status = "decision"
                proposal = document
                findings = ("The proposed amendment repair contains changes outside the verified scope. An explicit owner decision is required.", *findings)
                options = (_KEEP_SCOPE, repair_option(document))
        if status == "ready" and (feedback.blockers or feedback.checks):
            status, findings = "blocked", (*feedback.blockers, *("Required check pending or failed: " + name for name in feedback.checks))
        if status not in {"ready", "repair", "decision", "blocked"}:
            raise ValueError("Unexpected specification review response")
        detail = "\n".join((*findings, *options))
        body = "Specification candidate review (" + status + ")." + ("\n\n" + detail if detail else "")
        before = await self._refresh(engine, observation.binding_id, require_open=inline_merge and status == "ready")
        if before.ticket != ticket:
            return CandidateResult("deferred", "Candidate changed during review")
        posted = await asyncio.to_thread(self.publisher.publish_findings, review.binding, observation.head_sha, body)
        if inline_merge and status == "ready" and before.work.family and family_receipt:
            return PublishedPass(before, posted, body, detail, family_receipt)
        fresh = await self._refresh(engine, observation.binding_id)
        # Only our authenticated finding may advance the native observation
        # while its result is being published. Other transitions require review.
        if fresh.ticket != ticket:
            expected_reviews = tuple(item for item in fresh.observation.reviews if item.get("id") != posted)
            if fresh.observation.reviews == observation.reviews or expected_reviews != observation.reviews or fresh.ticket.identity.inputs_digest != ticket.identity.inputs_digest or fresh.observation.checks != observation.checks or fresh.observation.head_sha != observation.head_sha:
                return CandidateResult("deferred", "Candidate inputs changed during findings publication")
        current = fresh.ticket
        if status == "decision":
            if not self.state.record(current, "choice", detail, options=options, proposal=proposal, family=family_receipt):
                return CandidateResult("deferred", "The decision request was superseded")
            return CandidateResult("decision_required", detail, review.binding, current, options)
        if status == "repair":
            if repair is None or repair.status != "written" or repair.documents == review.documents:
                return CandidateResult("deferred", "Repair must produce a changed candidate for review")
            if not self.state.record_repair(current, detail, repair.documents, scope_review=scope_review, family=family_receipt):
                return CandidateResult("deferred", "A different assessment already settled this occurrence")
            return await self._publish_repair(engine, fresh)
        if not self.state.record(current, status, detail, family=family_receipt):
            return CandidateResult("deferred", "A different assessment already settled this occurrence")
        return CandidateResult(status, detail, review.binding, current)

    async def assess_next(self, engine: AutomationEngine) -> CandidateResult:
        observation = await engine.next_planning_pr_observation("specification", self.repository)
        return await self.assess(engine, observation)
