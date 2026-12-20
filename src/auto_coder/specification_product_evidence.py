"""Observe exact product Git objects, CI and independent PR gates for specification verification."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from .ci_observation import CIConclusion, WorkflowObservation
from .github_ci_observer import read_revision_ci_facts
from .hosted_issue_gate import HostedJob, require_current
from .issue_destination import implementation_branch
from .specification_candidate_checks import pending_required_checks
from .util.gh_cache import GitHubClient

if TYPE_CHECKING:
    from .managed_implementation_contract import ManagedImplementationContract


class ProductShapeError(ValueError):
    """The observed implementation changes violate the adopted specification workflow."""


def full_sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        raise ValueError("A full product Git object identity is required")
    return value


@dataclass(frozen=True)
class ProductRevision:
    repository: str
    issue_number: int
    branch: str
    sha: str
    base_sha: str
    pr_number: int | None = None
    binding_id: str = ""


def product_branch(github: GitHubClient, contract: ManagedImplementationContract) -> ProductRevision:
    adopted = contract.adoption
    product = adopted.pair.implementation
    repo, branch = product.canonical_name, implementation_branch(product, adopted.issue_number)
    owner, name = repo.split("/")
    api = github.api_for(repo, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
    identity = api.repos.get(owner, name)
    if identity.get("full_name") != repo or (product.repository_id is not None and identity.get("id") != product.repository_id):
        raise ValueError("The product repository identity changed")
    ref = api.git.get_ref(owner, name, "heads/" + branch)
    obj = ref.get("object") or {}
    if ref.get("ref") != "refs/heads/" + branch or obj.get("type") != "commit":
        raise ValueError("Current product branch ref is unavailable")
    sha = full_sha(obj.get("sha"))
    return ProductRevision(repo, adopted.issue_number, branch, sha, sha)


def product_pr(github: GitHubClient, contract: ManagedImplementationContract, number: int) -> tuple[ProductRevision, Mapping]:
    binding, adopted = contract.binding, contract.adoption
    product, spec = adopted.pair.implementation, adopted.pair.specification
    repo = product.canonical_name
    branch = implementation_branch(product, adopted.issue_number)
    if binding is None or (binding.purpose, binding.state, binding.members, binding.repository, binding.pr_number, binding.implementation_repository, binding.target_branch, binding.specification_repository, binding.specification_branch) != (
        "implementation",
        "confirmed",
        (adopted.issue_number,),
        repo,
        number,
        repo,
        branch,
        spec.canonical_name,
        spec.target_branch,
    ):
        raise ValueError("Implementation PR does not have the current confirmed product role")
    pr = github.get_pull_request_metadata_strict(repo, number)
    base, head = pr.get("base") or {}, pr.get("head") or {}
    base_repo, head_repo = base.get("repo") or {}, head.get("repo") or {}
    if (
        pr.get("number") != number
        or pr.get("state") != "open"
        or pr.get("merged") is not False
        or base.get("ref") != branch
        or base_repo.get("full_name") != repo
        or (product.repository_id is not None and base_repo.get("id") != product.repository_id)
        or head.get("ref") != binding.head_ref
        or not product.matches_pr_head(binding.head_repository, head_repo)
    ):
        raise ValueError("Native product PR no longer identifies the registered open head and base")
    return ProductRevision(repo, adopted.issue_number, branch, full_sha(head.get("sha")), full_sha(base.get("sha")), number, binding.binding_id), pr


def check_product_navigation(contract: ManagedImplementationContract, pr: Mapping) -> None:
    from .issue_context import extract_lifecycle_directive_issue_references

    adopted = contract.adoption
    repo, spec = adopted.pair.implementation.canonical_name, adopted.pair.specification
    body = pr.get("body") or ""
    for qualifier, number in extract_lifecycle_directive_issue_references(body):
        if number != adopted.issue_number or (qualifier and qualifier.casefold() != repo.casefold()):
            raise ProductShapeError(f"Product PR explicitly closes a different Issue from {repo}#{adopted.issue_number}")
    source_url = f"https://github.com/{spec.canonical_name}/blob/{adopted.commit}/{adopted.path}"
    pr_url = f"https://github.com/{spec.canonical_name}/pull/{adopted.pr_number}"
    for url in (source_url, pr_url):
        if not re.search(re.escape(url) + r"(?=$|[\s)>\]])", body):
            raise ProductShapeError(f"Product PR needs navigation to {source_url} and {pr_url}")


def _normalize_line_endings(content: bytes) -> bytes:
    return content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def check_product_diff(github: GitHubClient, contract: ManagedImplementationContract, target: ProductRevision, pr: Mapping) -> None:
    """Inspect all changed files including old rename paths and immutable content of changed blobs."""
    assert target.pr_number is not None
    changes = github.get_pr_changed_files_strict(target.repository, target.pr_number)
    if type(pr.get("changed_files")) is not int or len(changes) != pr["changed_files"] or not changes:
        raise ValueError("Product PR requires a complete nonempty product diff")
    owner, name = target.repository.split("/")
    api = github.api_for(target.repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
    seen = set()
    specification = contract.artifact.text.encode()
    spec_body = _normalize_line_endings(specification).strip()
    spec_object = b"blob " + str(len(specification)).encode() + b"\0" + specification
    for item in changes:
        path, status = item.get("filename"), item.get("status")
        if not isinstance(path, str) or not path or path in seen or status not in {"modified", "added", "removed", "renamed", "copied", "changed", "unchanged"}:
            raise ValueError("Malformed or duplicate changed-file identity")
        seen.add(path)
        paths = [path]
        if status == "renamed" or status == "copied":
            prior = item.get("previous_filename")
            if not isinstance(prior, str) or not prior:
                raise ValueError("Incomplete source path for a changed product file")
            paths.append(prior)
        if contract.adoption.path in paths:
            raise ProductShapeError("Product PR changes the temporary specification path")
        if status == "removed":
            continue
        sha = full_sha(item.get("sha"))
        if sha == hashlib.new("sha1" if len(sha) == 40 else "sha256", spec_object).hexdigest():
            raise ProductShapeError(f"Product PR copies the temporary specification into {path}")
        # Names and extensions do not establish that product source is free of a
        # wrapped planning document. Inspect immutable bytes even when no patch is returned.
        blob = api.git.get_blob(owner, name, sha)
        if blob.get("sha") != sha or blob.get("encoding") != "base64":
            raise ValueError("Changed product blob identity or content is unavailable")
        content = base64.b64decode("".join(blob["content"].split()), validate=True)
        canonical = b"blob " + str(len(content)).encode() + b"\0" + content
        if hashlib.new("sha1" if len(sha) == 40 else "sha256", canonical).hexdigest() != sha:
            raise ValueError("Product blob does not match its recorded digest")
        if spec_body and spec_body in _normalize_line_endings(content):
            raise ProductShapeError(f"Product PR embeds the temporary specification in {path}")


def check_product_ci(github: GitHubClient, target: ProductRevision, *, hosted: HostedJob | None = None, evidence: list[object] | None = None) -> None:
    """Require ordinary exact-revision CI plus all effective native branch requirements."""
    repo, sha = target.repository, target.sha
    api = github.api_for(repo, required_permissions={"actions": "read", "checks": "read"}, extra_headers={"Cache-Control": "no-cache"})
    facts = read_revision_ci_facts(api, repo, sha)
    if not facts:
        raise ValueError("No applicable exact-commit CI evidence is available")
    newest: dict[tuple[str, str], int] = {}
    for fact in facts:
        if isinstance(fact, WorkflowObservation) and fact.execution.attempt is not None:
            key = (fact.execution.workflow_id, fact.execution.run_id)
            newest[key] = max(newest.get(key, 0), fact.execution.attempt)
    for fact in facts:
        if isinstance(fact, WorkflowObservation) and fact.execution.attempt != newest.get((fact.execution.workflow_id, fact.execution.run_id)):
            continue
        if fact.conclusion not in {CIConclusion.SUCCESS, CIConclusion.NEUTRAL, CIConclusion.SKIPPED}:
            raise ValueError(f"An applicable product CI run is {fact.conclusion.value} at {sha}")
    runs = github.get_check_runs_for_ref_strict(repo, sha)
    if hosted:
        require_current(hosted, facts, runs)
    if evidence is not None:
        evidence.extend(asdict(fact) for fact in facts)
        evidence.extend(runs)
    pending = pending_required_checks(github, repo, target.branch, sha, runs, target.pr_number, evidence=evidence)
    if pending:
        raise ValueError("Product branch requirements are pending: " + ", ".join(pending))


def check_product_pr_gates(github: GitHubClient, target: ProductRevision, pr: Mapping, *, evidence: list[object] | None = None) -> None:
    from .pr_processor import _two_tier_gate_inputs

    assert target.pr_number is not None
    number = target.pr_number
    threads = github.get_pr_review_threads_strict(target.repository, number)
    if any(thread.comments_truncated or not thread.is_resolved for thread in threads):
        raise ValueError("An unresolved or incompletely observed review thread remains")
    reviews = github.get_pr_reviews_strict(target.repository, number, require_complete=True)
    latest: dict[str, str] = {}
    for row in reviews:
        state = row.get("state")
        if state in {"CHANGES_REQUESTED", "APPROVED", "DISMISSED"}:
            user = (row.get("user") or {}).get("login")
            if not isinstance(user, str) or not user:
                raise ValueError("Native product reviewer identity is unavailable")
            latest[user.casefold()] = state
    if "CHANGES_REQUESTED" in latest.values():
        raise ValueError("An outstanding native request for changes blocks this product revision")
    gate = _two_tier_gate_inputs(github, target.repository, dict(pr))
    if gate and (gate.head_sha != target.sha or gate.base_sha != target.base_sha or not gate.gate.authorize_merge(number, current_head_sha=target.sha, current_base_sha=target.base_sha, current_contract=gate.contract, current_policy=gate.policy)):
        raise ValueError("The configured strong reviewer has no current completion for this product revision")
    if evidence is not None:
        evidence.extend(asdict(thread) for thread in threads)
        evidence.extend(reviews)
        if gate:
            completion = gate.gate.reusable_completion(number, current_head_sha=target.sha, current_base_sha=target.base_sha, current_contract=gate.contract, current_policy=gate.policy)
            if not completion:
                raise ValueError("The exact strong-review completion changed")
            evidence.append(asdict(completion))
