"""Exact operator authorization for a retained Issue's manual publication."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping

from .local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobRecord, LocalJobState, LocalJobStore, default_local_job_db_path


@dataclass(frozen=True)
class IssuePublicationRecovery:
    repository: str
    job_id: str
    pr_number: int
    expected_head: str
    expected_parent: str
    expected_result: str
    expected_owner: str
    expected_execution: str
    expected_adoption: str
    reason: str


def validate_recovery(github, record: LocalJobRecord, commit: str, manifest: Mapping[str, object], request: IssuePublicationRecovery) -> tuple[Mapping[str, object], str]:
    """Read native evidence again on every replay; equality alone grants nothing."""
    validate_request(record, commit, request)
    workspace = Path(record.workspace_path)

    def git(*args: str) -> str:
        result = subprocess.run(["git", *args], cwd=workspace, capture_output=True, check=True)
        value = result.stdout.decode("utf-8", errors="surrogateescape")
        return value if "-z" in args else value.strip()

    def remote_head() -> None:
        if git("remote", "get-url", "origin") != record.publication_remote:
            raise ValueError("Recovery publication remote changed")
        lines = git("ls-remote", "--heads", "origin", f"refs/heads/{record.work_branch}").splitlines()
        if lines != [f"{request.expected_head}\trefs/heads/{record.work_branch}"]:
            raise ValueError("Recovery remote head is unavailable or changed")

    remote_head()
    # Fetch only the selected branch; this neither rewrites the retained HEAD
    # nor updates the remote. Both commits must be single direct children.
    git("fetch", "--no-tags", "origin", f"refs/heads/{record.work_branch}")
    for sha in (commit, request.expected_head):
        if git("rev-list", "--parents", "-n", "1", sha).split() != [sha, record.source_commit]:
            raise ValueError("Recovery requires the exact pinned direct parent")
    tree = git("rev-parse", f"{commit}^{{tree}}")
    if git("rev-parse", f"{request.expected_head}^{{tree}}") != tree:
        raise ValueError("Recovery full Git trees differ")
    # Compare native blobs with the authenticated result, independently of
    # index flags, filters, or a merely clean-looking worktree.
    files = manifest["workspace_files"]
    if not isinstance(files, dict):
        raise ValueError("Recovery result files are unavailable")
    entries = git("ls-tree", "-r", "-z", commit).split("\0")
    committed_paths = set()
    for entry in filter(None, entries):
        metadata, path = entry.split("\t", 1)
        mode, kind, oid = metadata.split()
        expected = files.get(path)
        if kind != "blob" or not isinstance(expected, dict):
            raise ValueError("Recovery commit contains an unauthenticated path")
        blob = subprocess.run(["git", "cat-file", "blob", oid], cwd=workspace, capture_output=True, check=True).stdout
        expected_mode = "120000" if expected.get("symlink") else "100755" if int(expected["mode"]) & 0o111 else "100644"
        if hashlib.sha256(blob).hexdigest() != expected.get("checksum") or mode != expected_mode:
            raise ValueError("Recovery commit differs from the authenticated result")
        committed_paths.add(path)
    from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES

    tracked = set(filter(None, git("ls-files", "--cached", "-z").split("\0")))
    untracked = set(filter(None, git("ls-files", "--others", "--exclude-standard", "-z").split("\0")))
    publishable = tracked | {path for path in untracked if not any(part in DISPOSABLE_DIRECTORY_NAMES for part in Path(path).parts)}
    if committed_paths != publishable.intersection(files):
        raise ValueError("Recovery commit omits authenticated publication paths")
    pr = github.get_issue_publication_pr_strict(record.repository, record.work_branch, request.pr_number)
    base, head = pr.get("base"), pr.get("head")
    if not isinstance(base, Mapping) or not isinstance(head, Mapping):
        raise ValueError("Recovery native PR identity is unavailable")
    base_repo, head_repo = base.get("repo"), head.get("repo")
    if (
        not isinstance(base_repo, Mapping)
        or not isinstance(head_repo, Mapping)
        or (pr.get("number"), pr.get("state"), base_repo.get("full_name"), base.get("ref"), head_repo.get("full_name"), head.get("ref"), head.get("sha"))
        != (request.pr_number, "open", record.repository, record.implementation_target_branch, record.repository, record.work_branch, request.expected_head)
    ):
        raise ValueError("Recovery native PR repository, refs, state or head changed")
    remote_head()
    return pr, tree


def recovery_evidence(record: LocalJobRecord, request: IssuePublicationRecovery, operator: str, tree: str) -> str:
    """Keep adoption authority distinct from push and provider-create effects."""
    return json.dumps(
        {
            "version": 1,
            "request": asdict(request),
            "operator": operator,
            "tree": tree,
            "owner_generation": record.owner_generation,
            "pair": record.specification_pair_identity,
            "base": record.implementation_target_branch,
            "head_ref": record.work_branch,
            "remote": record.publication_remote,
            "result_reference": record.result_reference,
            "upstream_attempt": record.upstream_attempt,
            "upstream_incarnation": record.upstream_incarnation,
        },
        sort_keys=True,
    )


def validate_request(record: LocalJobRecord, commit: str, request: IssuePublicationRecovery) -> None:
    if (request.repository, request.job_id, request.expected_parent, request.expected_result, request.expected_owner, request.expected_execution, request.expected_adoption) != (
        record.repository,
        record.job_id,
        record.source_commit,
        commit,
        record.owner_incarnation,
        record.execution_incarnation,
        record.adopted_specification_id,
    ):
        raise ValueError("Recovery contradicts the retained owner, result or adoption")
    if type(request.pr_number) is not int or request.pr_number <= 0 or not request.reason.strip() or any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (commit, request.expected_head, request.expected_parent)):
        raise ValueError("Recovery requires exact native commits, PR and operator reason")


def retained_recovery(record: LocalJobRecord, commit: str, evidence: str) -> tuple[IssuePublicationRecovery, str]:
    saved = json.loads(evidence)
    request = IssuePublicationRecovery(**saved["request"])
    validate_request(record, commit, request)
    operator, tree = saved["operator"], saved["tree"]
    if not isinstance(operator, str) or not operator or not isinstance(tree, str) or not re.fullmatch(r"[0-9a-f]{40}", tree) or evidence != recovery_evidence(record, request, operator, tree):
        raise ValueError("Recovery receipt contradicts current job authority")
    return request, operator


def validate_publication_receipts(store: LocalJobStore, record: LocalJobRecord, pr_number: int) -> None:
    """Positive publication receipts cannot be replaced by an operator grant."""
    for name in ("pr", "association"):
        effect = store.get_effect_strict(record.job_id, record.execution_incarnation, name)
        if effect is not None and effect.state == "completed" and effect.evidence != str(pr_number):
            raise ValueError(f"Completed {name} receipt names a different PR")
    dispatch = store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_dispatch")
    if dispatch is not None and dispatch.state == "completed" and dispatch.evidence.startswith(("accepted:", "reconciled:")) and dispatch.evidence.split(":", 1)[1] != str(pr_number):
        raise ValueError("Numbered provider receipt names a different PR")
    push = store.get_effect_strict(record.job_id, record.execution_incarnation, "push")
    commit = store.get_effect_strict(record.job_id, record.execution_incarnation, "commit")
    if push is not None and push.state == "completed" and (commit is None or commit.state != "completed" or push.evidence != commit.evidence):
        raise ValueError("Completed push receipt contradicts the retained result")


def is_local_job_publication_key(attempt: str) -> bool:
    """Recognize the LocalJobOffer.job_id key space, never execution authority.

    The Issue finalizer reserves the product role with the SHA-256 job ID.
    Native provider attempts have their own namespaced keys and do not
    depend on the availability of the local job database.
    """
    return re.fullmatch(r"[0-9a-f]{64}", attempt) is not None


class UnboundPublicationReadError(RuntimeError):
    """The secondary local job index could not be checked for an unregistered PR."""


def resolve_recovered_publication_origin(repository: str, pr: Mapping[str, object], github, *, ordinary_cloud: bool = False, ci: bool = False, ingress: bool = False) -> str | None:
    """Corroborate operator recovery or an explicitly requested controller publication.

    A role only locates evidence. Neither caller markers nor an accepted cloud
    task supply this authority. Continuation heads retain the original receipt
    and require fresh native ancestry and the current managed assignment.
    """
    from .codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository
    from .implementation_slots import ImplementationOwner, ImplementationSlotRepository, ImplementationSlotSnapshot
    from .issue_dispatch import IssueAttemptIdentity
    from .managed_implementation_contract import ManagedImplementationContracts
    from .managed_implementation_handoff import current_job_contract
    from .ordinary_issue_adapter import OrdinaryIssueAdapterComposition
    from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose

    number = pr.get("number")
    if type(number) is not int or number <= 0:
        return None
    ledger = WorkflowPrBindingRepository(repository)
    located = ledger.get_by_pr(number)
    role = located.binding
    if located.disposition is not WorkflowBindingDisposition.CONFIRMED or role is None or role.purpose != WorkflowPrPurpose.IMPLEMENTATION.value:
        if ingress and default_local_job_db_path().is_file():
            from .cloud_pr_followup import has_unbound_publication

            try:
                unbound = has_unbound_publication(repository, number)
            except (sqlite3.Error, OSError) as exc:
                raise UnboundPublicationReadError("Local publication index unavailable") from exc
            if unbound:
                raise ValueError("Controller publication lacks a confirmed product role")
        return None
    if not is_local_job_publication_key(role.publication_attempt):
        return None
    if not default_local_job_db_path().is_file():
        raise ValueError("Local publication store unavailable")
    store = LocalJobStore()
    record = store.get(role.publication_attempt)
    if record is None:
        raise ValueError("Local publication job unavailable")
    receipt = store.get_effect_strict(record.job_id, record.execution_incarnation, "operator_recovery")
    if not ingress and (receipt is None) != ordinary_cloud:
        return None
    contracts = ManagedImplementationContracts(github)
    organization, name = repository.split("/")
    admission = contracts.dispatch_guard.inspect(IssueAttemptIdentity(organization, name, record.target_number, record.upstream_attempt), import_legacy=False)
    if admission is None or admission.provider.casefold() not in OrdinaryIssueAdapterComposition.LOCAL_JOB_PROVIDERS or (admission.backend_name, admission.claim_incarnation) != (record.backend_name, record.upstream_incarnation) or admission.provider_reference not in {"", record.job_id}:
        raise ValueError("Publication has no matching local implementation admission")
    if ingress and receipt is None:
        # Resolve the provider from durable dispatch ownership, never the PR author.
        dispatch_receipt = store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_dispatch")
        if record.state != LocalJobState.SETTLED or not dispatch_receipt or dispatch_receipt.state != "completed":
            raise ValueError("Unverified controller publication")
        if admission.provider.casefold() != "codex-exec-cloud":
            return None
        ordinary_cloud = True
    if (record.repository, record.kind, record.state, record.invocation_outcome, record.provider_entered, record.diagnostic, role.members) != (
        repository,
        LocalJobKind.ISSUE_IMPLEMENTATION,
        LocalJobState.SETTLED,
        InvocationOutcome.COMPLETED,
        True,
        f"pr:{number}",
        (record.target_number,),
    ) or (receipt is not None and receipt.state != "completed"):
        raise ValueError("Manual publication lacks a settled local result and completed operator receipt")
    effects = {name: store.get_effect_strict(record.job_id, record.execution_incarnation, name) for name in ("commit", "pr", "association")}
    if any(effect is None or effect.state != "completed" for effect in effects.values()):
        raise ValueError("Manual publication lacks corroborating completed local receipts")
    commit = effects["commit"]
    assert commit is not None
    if receipt is None:
        push = store.get_effect_strict(record.job_id, record.execution_incarnation, "push")
        dispatch = store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_dispatch")
        if not push or push.state != "completed" or not re.fullmatch(r"[0-9a-f]{40}", commit.evidence) or not dispatch or dispatch.state != "completed" or dispatch.evidence not in {f"accepted:{number}", f"reconciled:{number}", "publisher returned after create boundary"}:
            raise ValueError("Missing ordinary controller publication receipts")
        expected_head = commit.evidence
    else:
        request, _ = retained_recovery(record, commit.evidence, receipt.evidence)
        if request.pr_number != number:
            raise ValueError("Manual publication receipt names another native PR")
        expected_head = request.expected_head
    validate_publication_receipts(store, record, number)
    artifact = store.get_execution_result_artifact(record.job_id, record.execution_incarnation)
    if artifact is None or (artifact.artifact_id, artifact.job_id, artifact.execution_incarnation, artifact.outcome) != (record.result_reference, record.job_id, record.execution_incarnation, InvocationOutcome.COMPLETED):
        raise ValueError("Manual publication's authenticated local result is unavailable")
    expected_id = hashlib.sha256(json.dumps([artifact.job_id, artifact.execution_incarnation, artifact.outcome.value, artifact.output], separators=(",", ":")).encode()).hexdigest()
    if artifact.artifact_id != expected_id:
        raise ValueError("Manual publication local result checksum is invalid")
    manifest = json.loads(artifact.output)
    if (manifest.get("source_commit"), manifest.get("work_branch"), manifest.get("workspace")) != (record.source_commit, record.work_branch, record.workspace_path) or not isinstance(manifest.get("workspace_files"), dict) or not isinstance(manifest.get("changed_files"), dict):
        raise ValueError("Manual publication's local result contradicts its receipt")
    owner = ImplementationOwner("issue", record.target_number)
    slots = ImplementationSlotRepository(repository, 1)
    if slots.owner_incarnation(owner) != record.owner_incarnation or slots.implementation_generation(owner) != record.owner_generation:
        raise ValueError("Manual publication's implementation owner changed")
    snapshot = slots.snapshot()
    if not isinstance(snapshot, ImplementationSlotSnapshot) or not any(item.owner == owner and number in item.implementation_prs for item in snapshot.owners):
        raise ValueError("Manual publication is not associated with its current owner")
    from .managed_implementation_contract import reuse_verified_implementation_artifacts
    from .recovered_family_validation import recovered_publication_family_phase
    from .specification_repository import specification_pair_identity

    def published_contract():
        if not ordinary_cloud:
            return current_job_contract(github, record, recovery=True)
        # A settled publication already has an attempt pin. Never re-admit
        # the source Issue or reconstruct its family to route a PR.
        contract = contracts.current(repository, record.target_number, expected_adoption_id=record.adopted_specification_id)
        if specification_pair_identity(contract.adoption.pair) != record.specification_pair_identity or not contracts.dispatch_guard.contract_admission(IssueAttemptIdentity(organization, name, record.target_number, record.upstream_attempt), record.upstream_incarnation):
            raise ValueError("Published Cloud implementation attempt changed")
        return contract

    proof = nullcontext() if ordinary_cloud else recovered_publication_family_phase(github, repository, record.target_number)
    with proof as phase, reuse_verified_implementation_artifacts():
        contract = published_contract()
        current = contracts.resolve_pr(repository, number, require_managed=True)
        if current is None or current.adoption != contract.adoption or current.binding != role:
            raise ValueError("Manual publication no longer owns the current managed assignment")
        provider = CodexPrAttributionRepository(repository).get(number)
        if provider.disposition is not AttributionDisposition.UNRESOLVED:
            raise ValueError("Manual publication conflicts with provider provenance evidence")

        def native_head() -> tuple[str, object]:
            native = github.get_issue_publication_pr_strict(repository, record.work_branch, number)
            base, head = native.get("base"), native.get("head")
            if not isinstance(base, Mapping) or not isinstance(head, Mapping):
                raise ValueError("Manual publication native PR identity is unavailable")
            base_repo, head_repo = base.get("repo"), head.get("repo")
            if (
                not isinstance(base_repo, Mapping)
                or not isinstance(head_repo, Mapping)
                or (native.get("number"), native.get("state"), base_repo.get("full_name"), base.get("ref"), head_repo.get("full_name"), head.get("ref")) != (number, "open", repository, record.implementation_target_branch, repository, record.work_branch)
            ):
                raise ValueError("Manual publication native PR coordinates changed")
            sha = head.get("sha")
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise ValueError("Manual publication native PR head is unavailable")
            return sha, base.get("sha")

        observed = native_head()
        supplied_head, supplied_base = pr.get("head"), pr.get("base")
        if not isinstance(supplied_head, Mapping) or not isinstance(supplied_base, Mapping):
            raise ValueError("Manual publication ingress coordinates are unavailable")
        supplied_head_repo, supplied_base_repo = supplied_head.get("repo"), supplied_base.get("repo")
        if (
            not isinstance(supplied_head_repo, Mapping)
            or not isinstance(supplied_base_repo, Mapping)
            or (pr.get("state"), supplied_base_repo.get("full_name"), supplied_base.get("ref"), supplied_head_repo.get("full_name"), supplied_head.get("ref"), supplied_head.get("sha")) != ("open", repository, record.implementation_target_branch, repository, record.work_branch, observed[0])
        ):
            raise ValueError("Manual publication ingress observation is stale")
        if supplied_base.get("sha") != observed[1]:
            raise ValueError("Manual publication ingress base observation is stale")
        origin = "operator-recovery"
        if observed[0] != expected_head:
            github.require_pr_publication_descendant_strict(repository, expected_head, observed[0])
            origin = "operator-recovery-continuation"
        if published_contract() != contract or contracts.resolve_pr(repository, number, require_managed=True) != current:
            raise ValueError("Manual publication managed assignment changed during validation")
        if phase is not None:
            phase.confirm()
        # The final native read may block. Validate local ownership, adoption
        # and receipts after it so changes during that wait cannot authorize CI.
        if native_head() != observed:
            raise ValueError("Manual publication identity changed during provenance validation")
        if slots.owner_incarnation(owner) != record.owner_incarnation or slots.implementation_generation(owner) != record.owner_generation:
            raise ValueError("Manual publication owner changed during validation")
        snapshot = slots.snapshot()
        if not isinstance(snapshot, ImplementationSlotSnapshot) or not any(item.owner == owner and number in item.implementation_prs for item in snapshot.owners):
            raise ValueError("Manual publication owner association changed during validation")
        # The closing native family scan is an independent observation. Recheck
        # local authority after it, before exposing any publication provenance.
        state = contracts.work.work(repository, record.target_number)
        identity = IssueAttemptIdentity(organization, name, record.target_number, record.upstream_attempt)
        if (
            state.terminal
            or state.adopted != contract.adoption
            or contracts.dispatch_guard.inspect(identity, import_legacy=False) != admission
            or store.get(record.job_id) != record
            or contracts.work.implementation_attempt_adoption(repository, record.target_number, record.upstream_attempt, record.upstream_incarnation) != contract.adoption.adoption_id
        ):
            raise ValueError("Manual publication authority changed during closing validation")
        if CodexPrAttributionRepository(repository).get(number).disposition is not AttributionDisposition.UNRESOLVED:
            raise ValueError("Manual publication provider provenance changed during validation")
        validate_publication_receipts(store, record, number)
        if ledger.get_by_pr(number).binding != role or store.get_effect_strict(record.job_id, record.execution_incarnation, "operator_recovery") != receipt or store.get_execution_result_artifact(record.job_id, record.execution_incarnation) != artifact:
            raise ValueError("Manual publication identity changed during provenance validation")
    if ordinary_cloud:
        from .cloud_pr_followup import publication_origin, verify_repair_history

        if admission.provider.casefold() != "codex-exec-cloud" or any(effect is None or store.get_effect_strict(record.job_id, record.execution_incarnation, effect.name) != effect for effect in (push, dispatch, *effects.values())):
            raise ValueError("Cloud publication authority changed")
        if ingress:
            return f"controller-publication:{record.job_id}"
        verify_repair_history(store, record, number, expected_head, observed[0], github=github, ci=ci)
        return publication_origin(store, record)
    return f"{origin}:{record.job_id}"
