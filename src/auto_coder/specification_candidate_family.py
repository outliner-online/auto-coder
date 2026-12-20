"""Read the submitted family and attributable sibling specifications for one candidate."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .managed_family import MANAGED_PUBLICATION_PREFIXES, FamilyBlocked, FamilyDeferred, FamilyMember, FamilyPlan, ManagedFamilyAuthority, OperatorAmendment, _Issue
from .objective_evidence import SubmittedIssueText
from .specification_artifact import SpecificationArtifactReference, SpecificationArtifactSuccess, canonical_specification_path, read_specification_artifact
from .specification_candidate_publication import CandidateIdentityError, CandidateScopeError, SpecificationCandidatePublisher, _checkout_objects, _missing_ref, _sha
from .specification_candidate_state import CandidateFamilyReceipt
from .specification_repository import ResolvedSpecificationPair
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrPurpose


@dataclass(frozen=True)
class FamilyContract:
    issue: int
    repository: str
    pr_number: int
    reviewed_head: str
    path: str
    document: str


@dataclass(frozen=True)
class CandidateFamilyEvidence:
    plan_id: str
    implementation_repository: str
    specification_repository: str
    parent: FamilyMember
    children: tuple[FamilyMember, ...]
    groups: tuple[tuple[int, ...], ...]
    selected: tuple[int, ...]
    sibling_contracts: tuple[FamilyContract, ...]
    unconfirmed_siblings: tuple[int, ...] = ()
    submission_request: str = ""
    # Only used within a review turn. Native timestamps and live text are
    # neither model inputs nor part of a persisted family receipt.
    observed_issues: tuple[_Issue, ...] = field(default=(), repr=False, compare=False)

    def review_scope(self) -> dict:
        scope = asdict(self)
        scope.pop("submission_request")
        scope.pop("observed_issues")
        for member in (scope["parent"], *scope["children"]):
            member.pop("submission")
        return scope

    def receipt(self, checks: dict[str, str]) -> CandidateFamilyReceipt:
        scope = self.review_scope()
        for contract in scope["sibling_contracts"]:
            contract["document_sha256"] = hashlib.sha256(contract.pop("document").encode()).hexdigest()
        return CandidateFamilyReceipt(scope, checks)

    def digest(self) -> str:
        return self.receipt({}).scope_digest()


def selected_original_issues(family: CandidateFamilyEvidence) -> tuple[SubmittedIssueText, ...]:
    members = {item.issue: item for item in (family.parent, *family.children)}
    sources = []
    for number in family.selected:
        member = members[number]
        source = member.submission
        prefix = f"managed-family-submission:{family.submission_request}:issue-id={member.native_id}:updated-at="
        if source is None or not source.source_identity.startswith(prefix) or not source.source_identity.removeprefix(prefix) or not source.matches(family.implementation_repository, number, member.native_id, source.source_identity, member.objective):
            raise FamilyDeferred(f"Complete original submitted Issue text is unavailable for {family.implementation_repository}#{number} in plan {family.plan_id}")
        sources.append(source)
    return tuple(sources)


def _integrated_contract(plan: FamilyPlan, number: int, pr: int, head: str, commit: str, publisher: SpecificationCandidatePublisher, checkout: Path) -> FamilyContract:
    p, s = plan.pair.implementation.canonical_name, plan.pair.specification.canonical_name
    _checkout_objects(checkout, s, commit, github=publisher.github)
    ref = SpecificationArtifactReference(p, s, number, commit, canonical_specification_path(number))
    artifact = read_specification_artifact(checkout, s, ref)
    if not isinstance(artifact, SpecificationArtifactSuccess):
        raise FamilyDeferred(f"Cannot verify sibling artifact {s}:{commit}:{ref.path}: {artifact.cause}")
    return FamilyContract(number, s, pr, _sha(head), ref.path, artifact.text)


def remote_publication_pending(publisher: SpecificationCandidatePublisher, repository: str, branch: str) -> bool:
    """A lost create response or existing branch is not an undrafted sibling."""
    if publisher.github.find_pr_by_head_branch_strict(repository, branch) is not None:
        return True
    api = publisher.github.api_for(repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
    try:
        api.git.get_ref(*repository.split("/"), "heads/" + branch)
    except Exception as exc:
        if _missing_ref(exc):
            return False
        raise
    return True


def _sibling_contracts(authority: ManagedFamilyAuthority, plan: FamilyPlan, selected: tuple[int, ...], publisher: SpecificationCandidatePublisher, checkout: Path) -> tuple[tuple[FamilyContract, ...], tuple[int, ...]]:
    p, s = plan.pair.implementation.canonical_name, plan.pair.specification.canonical_name
    store = authority.store.work
    evidence, unconfirmed = [], []
    open_snapshots: dict[str, tuple[str, dict[int, str]]] = {}
    for member in plan.children:
        n = member.issue
        if n in selected:
            continue
        work = store.work(p, n)
        adopted = work.adopted
        if adopted:
            if (adopted.repository, adopted.issue_number, adopted.pair, adopted.specification_repository, adopted.path) != (p, n, plan.pair, s, canonical_specification_path(n)):
                raise FamilyBlocked("A sibling's retained specification belongs to different work")
            evidence.append(_integrated_contract(plan, n, adopted.pr_number, adopted.head_sha, adopted.commit, publisher, checkout))
        if not work.hold:
            continue
        op = store.specification(work.hold)
        if op is None or op.pair != plan.pair:
            raise FamilyDeferred("The sibling's ordered specification operation is unavailable")
        binding = op.binding
        if (binding.implementation_repository, binding.repository, binding.target_branch, binding.purpose) != (p, s, plan.pair.specification.target_branch, WorkflowPrPurpose.SPECIFICATION.value) or n not in binding.members:
            raise FamilyBlocked("The pending sibling role does not own the expected specification")
        # An unpublished group has only its submitted fixed Objectives. Once a
        # role has a native PR, unreadable bytes must never become an empty draft.
        current = publisher.ledger_for(s).get_active(n, WorkflowPrPurpose.SPECIFICATION, implementation_repository=p)
        if current.disposition is WorkflowBindingDisposition.NOT_FOUND and op.state == "preparing":
            continue
        if not current.binding or current.binding.binding_id != binding.binding_id:
            raise FamilyDeferred("The sibling specification role is ambiguous or unavailable")
        binding = current.binding
        if current.disposition is WorkflowBindingDisposition.RESERVED and binding.pr_number is None:
            if remote_publication_pending(publisher, s, binding.head_ref):
                unconfirmed.append(n)
            continue
        if current.disposition is not WorkflowBindingDisposition.CONFIRMED or binding.pr_number is None:
            raise FamilyDeferred("The sibling specification publication is unconfirmed")
        pr = publisher.github.get_pull_request_metadata_strict(s, binding.pr_number)
        base, head = pr["base"], pr["head"]
        if (pr["number"], base["repo"]["full_name"], base["ref"], head["repo"]["full_name"], head["ref"]) != (binding.pr_number, s, binding.target_branch, s, binding.head_ref) or (
            plan.pair.specification.repository_id is not None and (base["repo"].get("id"), head["repo"].get("id")) != (plan.pair.specification.repository_id,) * 2
        ):
            raise FamilyBlocked("Native sibling PR identity differs from its recorded S role")
        sha = _sha(head["sha"])
        if pr["state"] == "open":
            if binding.binding_id not in open_snapshots:
                open_snapshots[binding.binding_id] = (sha, publisher.snapshot(binding, checkout, sha, repository_id=plan.pair.specification.repository_id).documents)
            prior_head, documents = open_snapshots[binding.binding_id]
            if prior_head != sha:
                raise FamilyDeferred("Sibling group changed HEAD during family inspection")
            evidence.append(FamilyContract(n, s, binding.pr_number, sha, canonical_specification_path(n), documents[n]))
        elif pr["state"] == "closed" and pr.get("merged") is True and op.ticket and op.ticket.identity.head_sha == sha:
            integrated = _integrated_contract(plan, n, binding.pr_number, sha, _sha(pr.get("merge_commit_sha")), publisher, checkout)
            if hashlib.sha256(integrated.document.encode()).hexdigest() != op.member_digests.get(n):
                raise FamilyBlocked("The integrated sibling specification differs from its reviewed bytes")
            evidence.append(integrated)
        else:
            raise FamilyDeferred("Awaiting an attributable disposition of the sibling specification PR")
    return tuple(dict.fromkeys(evidence)), tuple(unconfirmed)


def family_evidence(
    authority: ManagedFamilyAuthority,
    repository: str,
    members: tuple[int, ...],
    attempt: str,
    pair: ResolvedSpecificationPair,
    publisher: SpecificationCandidatePublisher,
    checkout: Path,
    *,
    registering: bool = False,
    amendment: OperatorAmendment | None = None,
    before_publication: CandidateFamilyEvidence | None = None,
    require_open: bool = False,
) -> CandidateFamilyEvidence | None:
    """Match the initial submission or a formally ordered amendment."""
    record = authority.store.by_attempt(repository, attempt)
    if record is not None:
        plan, group = record
    else:
        claimed = [authority.store.for_issue(repository, n) for n in members]
        if not any(claimed):
            if attempt.startswith(MANAGED_PUBLICATION_PREFIXES):
                raise FamilyDeferred("No retained family submission for this managed publication")
            return None
        plan = next(item for item in claimed if item is not None)
        if any(item != plan for item in claimed) or plan.tracking and plan.root.issue in members:
            raise FamilyBlocked("A candidate cannot combine tracking, unrelated or cross-family work")
        group = plan.group_for(members[0])
        if amendment and registering and amendment.plan == plan and amendment.attempt == attempt and members == (amendment.revision.issue_number,):
            group = members
        for n in members:
            current = authority.store.work.work(repository, n)
            operation = authority.store.work.specification(current.hold) if current.hold else None
            if not (current.adopted and (registering or operation and operation.binding.publication_attempt == attempt)):
                raise FamilyBlocked("The candidate has no registered family group or attributable amendment")
    if group != members or plan.pair != pair:
        raise FamilyBlocked("The candidate members or repository pair differ from the submitted group")
    if before_publication is not None:
        if before_publication.plan_id != plan.plan_id or before_publication.selected != members or not before_publication.observed_issues:
            raise FamilyBlocked("No matching pre-publication family observation")
        observed = authority.verify(plan, before_publication=before_publication.observed_issues)
    else:
        observed = authority.verify(plan, publishing=registering and attempt.startswith(MANAGED_PUBLICATION_PREFIXES))
    if require_open and any(item.number in members and item.state != "open" for item in observed):
        raise FamilyBlocked("A selected specification member is no longer open")
    try:
        evidence, unconfirmed = _sibling_contracts(authority, plan, members, publisher, checkout)
    except (FamilyBlocked, FamilyDeferred):
        raise
    except (CandidateIdentityError, CandidateScopeError) as exc:
        raise FamilyBlocked(f"Invalid sibling candidate: {exc}") from exc
    except Exception as exc:
        raise FamilyDeferred(f"Cannot read the submitted sibling specification: {exc}") from exc
    return CandidateFamilyEvidence(plan.plan_id, repository, pair.specification.canonical_name, plan.root, plan.children, plan.groups, members, evidence, unconfirmed, plan.request_id, observed)
