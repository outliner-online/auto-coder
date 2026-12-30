"""Publish and read repository-qualified, exact-revision specification candidates."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ghapi.core import GhApi

from .git_info import parse_github_repo_from_url
from .github_app_reviewer import GitHubAppReviewer, load_reviewer_app_config
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .specification_artifact import SpecificationArtifactReference, SpecificationArtifactSuccess, canonical_specification_path, read_specification_artifact
from .specification_events import begin_specification, confirm_specification, fence_specification_mutation
from .specification_repository import ResolvedSpecificationPair
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrMemberIdentity, WorkflowPrPurpose

_COMMIT = """mutation SpecificationCandidateCommit($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}"""


class CandidateIdentityError(ValueError):
    """The native repository is not the qualified destination for review effects."""


class CandidateScopeError(ValueError):
    """A deterministically invalid change or document on a verified candidate."""


@dataclass(frozen=True)
class CandidateSnapshot:
    head_sha: str
    base_sha: str
    changed_paths: tuple[str, ...]
    artifacts: dict[int, SpecificationArtifactSuccess]
    invalid_contracts: tuple[str, ...] = ()
    repair_inputs: dict[int, str] = field(default_factory=dict)

    @property
    def documents(self) -> dict[int, str]:
        """Raw member documents for review; only artifacts have an authoritative manifest."""
        return {**{n: artifact.text for n, artifact in self.artifacts.items()}, **self.repair_inputs}


def _sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise ValueError("An exact full Git commit SHA is required")
    return value


def _reviewer(repository: str) -> GitHubAppReviewer:
    return GitHubAppReviewer(load_reviewer_app_config(repo_name=repository))


def _git(checkout: Path, *args: str) -> bytes:
    return subprocess.run(["git", "--no-replace-objects", *args], cwd=checkout, capture_output=True, check=True).stdout


def _native_pr(github: GitHubClient, binding: WorkflowPrBinding, number: int, repository_id: int | None = None) -> tuple[str, str]:
    return _validate_native_pr(binding, number, github.get_pull_request_metadata_strict(binding.repository, number), repository_id)


def _validate_native_pr(binding: WorkflowPrBinding, number: int, pr: dict, repository_id: int | None = None) -> tuple[str, str]:
    head, base = pr["head"], pr["base"]
    if repository_id is not None and (head["repo"].get("id"), base["repo"].get("id")) != (repository_id, repository_id):
        raise CandidateIdentityError("The native specification PR does not belong to the submitted S repository identity")
    if (
        pr["number"] != number
        or pr["state"] != "open"
        or head["repo"]["full_name"] != binding.head_repository
        or head["ref"] != binding.head_ref
        or base["repo"]["full_name"] != binding.repository
        or base["ref"] != binding.target_branch
        or (binding.pr_number is None and f"<!-- specification-binding:{binding.binding_id} -->" not in (pr.get("body") or "").splitlines())
    ):
        raise RuntimeError("Open specification PR identity does not match its publication reservation")
    return _sha(head["sha"]), _sha(base["sha"])


def _checkout_objects(checkout: Path, repository: str, *commits: str, github: GitHubClient | None = None) -> None:
    origin = parse_github_repo_from_url(_git(checkout, "remote", "get-url", "origin").decode().strip())
    if origin is None or origin.casefold() != repository.casefold():
        raise ValueError("Git checkout origin does not match the recorded repository")
    for commit in commits:
        sha = _sha(commit)
        try:
            _git(checkout, "cat-file", "-e", sha + "^{commit}")
        except subprocess.CalledProcessError:
            _fetch_objects(checkout, repository, (sha,), github=github)
            _git(checkout, "cat-file", "-e", sha + "^{commit}")


def _fetch_objects(checkout: Path, repository: str, objects: tuple[str, ...], *, github: GitHubClient | None = None, timeout: float = 120, full_commit: bool = False) -> None:
    """Acquire named objects through the existing repository-scoped read authority."""
    remote = f"https://github.com/{repository}.git"
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    options = ["-c", "http.followRedirects=false"]
    fetch_options: list[str] = []
    if full_commit:
        if len(objects) != 1:
            raise ValueError("Full product acquisition requires one exact commit")
        _sha(objects[0])
        # This mode is used only in an empty disposable repository, never in P.
        options += ["-c", "fetch.unpackLimit=1", "-c", "pack.threads=1"]
        fetch_options = ["--depth=1", "--no-filter", "--no-recurse-submodules", "--no-auto-maintenance", "--no-write-commit-graph"]
    if isinstance(github, GitHubClient) and getattr(github, "_auth_provider", None) is not None:
        credential = github._credential_for(repository, {"contents": "read"})
        if credential.repository.casefold() != repository.casefold() or credential.api_origin != "https://api.github.com" or not credential.token:
            raise ValueError("No matching repository credential for the requested Git object")
        auth = base64.b64encode(("x-access-token:" + credential.token).encode()).decode("ascii")
        # The read credential applies only to this fetch and this repository URL.
        env["AUTO_CODER_GIT_READ_HEADER"] = "Authorization: Basic " + auth
        options += ["--config-env=http." + remote + ".extraHeader=AUTO_CODER_GIT_READ_HEADER"]
    result = subprocess.run(
        ["git", "--no-replace-objects", *options, "fetch", "--no-tags", "--no-write-fetch-head", *fetch_options, "--", remote, *objects],
        cwd=checkout,
        capture_output=True,
        env=env,
        timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(f"Could not fetch the recorded Git objects from {repository}")


def _changed_paths(binding: WorkflowPrBinding, checkout: Path, base: str, head: str) -> tuple[str, ...]:
    # A rename is a deletion and addition, even when its destination is allowed.
    fields = _git(checkout, "diff", "--no-renames", "--name-status", "-z", base + "..." + head, "--").split(b"\0")[:-1]
    changes = {fields[i + 1].decode(): fields[i] for i in range(0, len(fields), 2)}
    allowed = {canonical_specification_path(n) for n in binding.members}
    if not changes or not set(changes) <= allowed or any(status not in {b"A", b"M"} for status in changes.values()):
        raise CandidateScopeError("Specification PR changes paths or operations outside its declared artifacts")
    return tuple(sorted(changes))


def _documents_at(binding: WorkflowPrBinding, checkout: Path, commit: str) -> dict[int, str]:
    documents = {}
    for number in binding.members:
        path = canonical_specification_path(number)
        entry = _git(checkout, "ls-tree", "-z", "--full-tree", commit, "--", path)
        if not entry:
            continue
        metadata, name = entry.rstrip(b"\0").split(b"\t", 1)
        mode, kind, blob = metadata.split()
        if name != path.encode() or kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise CandidateScopeError(f"Specification artifact {path} is not a regular document")
        text = _git(checkout, "cat-file", "blob", blob.decode()).decode("utf-8")
        if "\x00" in text:
            raise CandidateScopeError(f"Specification artifact {path} contains binary data")
        documents[number] = text
    return documents


AMENDMENT_MAX_BYTES = 96 * 1024


@dataclass(frozen=True)
class AmendmentEvidence:
    binding_id: str
    publication_attempt: str
    issue: int
    adoption_id: str
    adopted_commit: str
    adopted_document: str
    initial_commit: str
    approved_document: str


def amendment_evidence(binding: WorkflowPrBinding, checkout: Path, base: str, head: str, source: str, adoption_id: str, adopted_commit: str, adopted_digest: str) -> AmendmentEvidence:
    """Recover only the original canonical publication from already acquired snapshot objects."""
    (issue,) = binding.members
    path = canonical_specification_path(issue)
    commits = _git(checkout, "rev-list", "--first-parent", "--max-count=33", base + ".." + head).decode().splitlines()
    if not commits or len(commits) > 32:
        raise ValueError("Cannot identify the initial amendment within 32 commits")
    first = commits[-1]
    parents = _git(checkout, "show", "-s", "--format=%P", first).decode().split()
    if len(parents) != 1:
        raise ValueError("Ambiguous amendment parent")
    parent = parents[0]
    _git(checkout, "merge-base", "--is-ancestor", parent, base)
    _git(checkout, "merge-base", "--is-ancestor", adopted_commit, parent)
    _changed_paths(binding, checkout, parent, first)
    for commit in {parent, first}:
        if int(_git(checkout, "cat-file", "-s", f"{commit}:{path}")) > AMENDMENT_MAX_BYTES:
            raise ValueError("Amendment document exceeds 96 KiB")
    original = _documents_at(binding, checkout, parent)[issue]
    approved = _documents_at(binding, checkout, first)[issue]
    if hashlib.sha256(original.encode()).hexdigest() != adopted_digest or approved == original:
        raise ValueError("Amendment parent differs from the retained adoption or has no change")
    title, body = _message(binding, source, _additions({issue: approved}))
    if _git(checkout, "show", "-s", "--format=%B", first).decode().rstrip("\n") != title + "\n\n" + body:
        raise ValueError("Initial amendment commit lacks the registered publication evidence")
    return AmendmentEvidence(binding.binding_id, binding.publication_attempt, issue, adoption_id, adopted_commit, original, first, approved)


def _additions(documents: Mapping[int, str]) -> list[dict[str, str]]:
    return [{"path": canonical_specification_path(n), "contents": base64.b64encode(documents[n].encode("utf-8")).decode("ascii")} for n in sorted(documents)]


def _message(binding: WorkflowPrBinding, source_sha: str, additions: list[dict[str, str]]) -> tuple[str, str]:
    payload_hash = hashlib.sha256(json.dumps(additions, sort_keys=True).encode()).hexdigest()
    return f"Update specifications for {binding.implementation_repository}", f"Specification binding: {binding.binding_id}\nImplementation source: {source_sha}\nDocuments: {payload_hash}"


def _decision_message(body: str, request_id: str) -> str:
    return f"{body}\nAmendment request: {request_id}"


def matches_decision_commit(checkout: Path, binding: WorkflowPrBinding, source: str, documents: Mapping[int, str], head: str, parent: str, tree: str, request_id: str) -> bool:
    """Check the native snapshot against the saved CAS without reissuing any writes."""
    title, body = _message(binding, source, _additions(documents))
    expected = title + "\n\n" + _decision_message(body, request_id)
    if int(_git(checkout, "cat-file", "-s", _sha(head))) > AMENDMENT_MAX_BYTES:
        return False
    raw = _git(checkout, "cat-file", "commit", head)
    headers, _, message = raw.partition(b"\n\n")
    ancestry = [line for line in headers.splitlines() if line.startswith((b"tree ", b"parent "))]
    return ancestry == [b"tree " + tree.encode(), b"parent " + parent.encode()] and message.rstrip(b"\n") == expected.encode()


def _missing_ref(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return status == 404


def _planned_tree(api: GhApi, owner: str, repo: str, parent: str, additions: list[dict[str, str]]) -> str:
    base_tree = api.git.get_commit(owner, repo, parent)["tree"]["sha"]

    def entries(tree: str) -> dict:
        listing = api.git.get_tree(owner, repo, tree)
        if listing.get("truncated") is not False:
            raise RuntimeError("Cannot verify the paths in the specification tree")
        return {entry["path"]: entry for entry in listing["tree"]}

    directory = entries(base_tree).get("changes")
    if directory and directory["type"] != "tree":
        raise CandidateScopeError("A specification write would replace the changes directory's existing Git entry")
    children = entries(directory["sha"]) if directory else {}
    files = []
    for item in additions:
        prior = children.get(item["path"].split("/")[1])
        if prior and (prior["type"] != "blob" or prior["mode"] not in {"100644", "100755"}):
            raise CandidateScopeError("A specification write would replace a non-document Git entry")
        files.append({"path": item["path"], "type": "blob", "mode": prior["mode"] if prior else "100644", "content": base64.b64decode(item["contents"]).decode("utf-8")})
    return _sha(api.git.create_tree(owner, repo, tree=files, base_tree=base_tree)["sha"])


def specification_candidate_branch(publication_attempt: str) -> str:
    return "auto-coder/specification/" + hashlib.sha256(publication_attempt.encode()).hexdigest()


class SpecificationCandidatePublisher:
    """The controller owns all writes. The supplied GitHub client must have access to S."""

    def __init__(
        self,
        github: GitHubClient,
        *,
        ledger_for: Callable[[str], WorkflowPrBindingRepository] = WorkflowPrBindingRepository,
        reviewer_for: Callable[[str], GitHubAppReviewer] = _reviewer,
    ) -> None:
        self.github = github
        self.ledger_for = ledger_for
        self.reviewer_for = reviewer_for

    def reserve(self, pair: ResolvedSpecificationPair, members: tuple[WorkflowPrMemberIdentity, ...], publication_attempt: str, *, preview: bool = False, binding_id: str | None = None) -> WorkflowPrBinding:
        """Reserve the qualified creation intent without sending a GitHub mutation."""
        product, spec = pair.implementation, pair.specification
        numbers = tuple(sorted(m.issue_number for m in members))
        if (
            not numbers
            or not publication_attempt.strip()
            or len(set(numbers)) != len(numbers)
            or any(m.implementation_repository != product.canonical_name for m in members)
            or product.canonical_name.casefold() == spec.canonical_name.casefold()
            or (product.repository_id is not None and product.repository_id == spec.repository_id)
        ):
            raise ValueError("Distinct repository pair and exact owned specification member set are required")
        branch = specification_candidate_branch(publication_attempt)
        if branch == spec.target_branch:
            raise ValueError("Specification candidate branch must differ from the target branch")
        ledger = self.ledger_for(spec.canonical_name)
        if len(numbers) > 1:
            reservation = ledger.reserve_grouped_specification(
                target_branch=spec.target_branch,
                head_repository=spec.canonical_name,
                head_ref=branch,
                selected_members=members,
                publication_attempt=publication_attempt,
                specification_repository=spec.canonical_name,
                specification_branch=spec.target_branch,
                preview=preview,
                binding_id=binding_id,
            )
        else:
            reservation = ledger.reserve(
                target_branch=spec.target_branch,
                head_repository=spec.canonical_name,
                head_ref=branch,
                purpose=WorkflowPrPurpose.SPECIFICATION,
                members=numbers,
                publication_attempt=publication_attempt,
                implementation_repository=product.canonical_name,
                specification_repository=spec.canonical_name,
                specification_branch=spec.target_branch,
                preview=preview,
                binding_id=binding_id,
            )
        binding = reservation.binding
        if binding is None or reservation.disposition not in {WorkflowBindingDisposition.RESERVED, WorkflowBindingDisposition.CONFIRMED}:
            raise RuntimeError(reservation.diagnostic or "Could not reserve the specification PR")
        return binding

    def publish(
        self,
        pair: ResolvedSpecificationPair,
        members: tuple[WorkflowPrMemberIdentity, ...],
        publication_attempt: str,
        source_sha: str,
        documents: Mapping[int, str],
        expected_head: str,
        *,
        authorize: Callable[[], object] | None = None,
        pin_initial: Callable[[str, str], None] | None = None,
        on_confirmed: Callable[[str], None] | None = None,
        prepare_decision: Callable[[str, bool], str] | None = None,
    ) -> WorkflowPrBinding:
        """Draft at the expected S base or repair at the expected candidate head.

        A retry uses the same attempt, source, documents and expected parent.
        Branch updates use a native server-side compare-and-swap. An ambiguous
        result is reconciled against Git and the prior publication reservation.
        """
        _sha(source_sha)
        _sha(expected_head)
        if {member.issue_number for member in members} != set(documents):
            raise ValueError("Distinct repository pair and exact owned specification member set are required")
        additions = _additions(documents)
        binding = self.reserve(pair, members, publication_attempt)
        spec = pair.specification
        ledger = self.ledger_for(binding.repository)
        lock = lock_path(binding.repository, ledger.path, "specification-publication", binding.binding_id)
        ensure_lock_directory(lock)
        with file_lock(lock):
            return self._publish_reserved(binding, ledger, spec.repository_id, source_sha, expected_head, additions, authorize, pin_initial, on_confirmed, prepare_decision)

    def _publish_reserved(
        self,
        binding: WorkflowPrBinding,
        ledger: WorkflowPrBindingRepository,
        repository_id: int | None,
        source_sha: str,
        expected_head: str,
        additions: list[dict[str, str]],
        authorize: Callable[[], object] | None,
        pin_initial: Callable[[str, str], None] | None,
        on_confirmed: Callable[[str], None] | None,
        prepare_decision: Callable[[str, bool], str] | None,
    ) -> WorkflowPrBinding:
        repository = binding.repository
        owner, repo = repository.split("/")
        api = self.github.api_for(repository, required_permissions={"contents": "write", "pull_requests": "write"}, extra_headers={"Cache-Control": "no-cache"})
        actual_repo = api.repos.get(owner, repo)
        if actual_repo.get("full_name") != repository or (repository_id is not None and actual_repo.get("id") != repository_id):
            raise RuntimeError("Specification repository no longer matches the recorded pair")
        existing = self.github.find_pr_by_head_branch_strict(repository, binding.head_ref)
        if existing is not None:
            number = existing["number"]
            _native_pr(self.github, binding, number)
            if binding.pr_number is not None and binding.pr_number != number:
                raise RuntimeError("Conflicting specification PR owns the candidate branch")
        elif binding.pr_number is not None:
            raise RuntimeError("Confirmed specification PR is unavailable")

        branch = binding.head_ref
        headline, message = _message(binding, source_sha, additions)
        if authorize:
            authorize()
        planned = _planned_tree(api, owner, repo, expected_head, additions)
        try:
            ref = api.git.get_ref(owner, repo, "heads/" + branch)
        except Exception as exc:
            if not _missing_ref(exc):
                raise
            if existing is not None or _sha(api.git.get_ref(owner, repo, "heads/" + binding.target_branch)["object"]["sha"]) != expected_head:
                raise RuntimeError("Candidate branch is missing or the specification base changed") from exc
            # Publish the first complete tree atomically. A branch already
            # present at the base SHA is never adopted as ours by coincidence.
            if authorize:
                authorize()
            first = api.git.create_commit(owner, repo, message=headline + "\n\n" + message, tree=planned, parents=[expected_head])
            if authorize:
                authorize()
            ref = api.git.create_ref(owner, repo, ref="refs/heads/" + branch, sha=_sha(first["sha"]))
        current = _sha(ref["object"]["sha"])
        if prepare_decision:
            message = _decision_message(message, prepare_decision(planned, current == expected_head))
        if current != expected_head:
            # Recovery of a successful CAS whose response or subsequent PR
            # creation was lost. Another attempt or another parent is stale.
            commit = api.git.get_commit(owner, repo, current)
            if commit["tree"]["sha"] != planned or [p["sha"] for p in commit["parents"]] != [expected_head] or commit["message"].rstrip("\n") != headline + "\n\n" + message:
                raise RuntimeError("Candidate branch changed since the requested authoring revision")
        elif existing is None:
            raise RuntimeError("Unregistered pre-existing specification branch cannot be adopted")
        else:
            commit_input = {
                "branch": {"repositoryNameWithOwner": repository, "branchName": branch},
                "expectedHeadOid": expected_head,
                "message": {"headline": headline, "body": message},
                "fileChanges": {"additions": additions},
            }
            if authorize:
                authorize()
            fence_specification_mutation(binding, expected_head)
            result = self.github.graphql_query(_COMMIT, {"input": commit_input}, repo_name=repository, required_permissions={"contents": "write"})
            current = _sha(result["data"]["createCommitOnBranch"]["commit"]["oid"])
        if pin_initial:
            pin_initial(binding.binding_id, current)
        confirmed = self._confirm_pr(binding, ledger, current, number if existing is not None else None, authorize)
        if on_confirmed:
            on_confirmed(current)
        return confirmed

    def _confirm_pr(self, binding: WorkflowPrBinding, ledger: WorkflowPrBindingRepository, current: str, number: int | None, authorize: Callable[[], object] | None) -> WorkflowPrBinding:
        repository, branch = binding.repository, binding.head_ref
        if number is None:
            owner, repo = repository.split("/")
            api = self.github.api_for(repository, required_permissions={"pull_requests": "write"})
            marker = f"<!-- specification-binding:{binding.binding_id} -->"
            issues = ", ".join(f"{binding.implementation_repository}#{number}" for number in binding.members)
            if authorize:
                authorize()
            created = api.pulls.create(owner, repo, title=f"Change specification for {issues}", body=f"{marker}\n\nSpecification for {issues}.", head=branch, base=binding.target_branch)
            number = created["number"]
        observation = begin_specification(binding, number, publication_readback=True)
        native = self.github.get_pull_request_metadata_strict(repository, number)
        observed, _ = _validate_native_pr(binding, number, native)
        if observed != current:
            raise RuntimeError("Specification PR changed before publication could be confirmed")
        confirmed = ledger.confirm(binding.binding_id, number, repository=repository, target_branch=binding.target_branch, head_repository=binding.head_repository, head_ref=branch)
        if confirmed.disposition is not WorkflowBindingDisposition.CONFIRMED or confirmed.binding is None:
            raise RuntimeError(confirmed.diagnostic or "Could not confirm the specification PR")
        confirm_specification(observation, confirmed.binding, native)
        return confirmed.binding

    def reconcile(
        self, binding: WorkflowPrBinding, pair: ResolvedSpecificationPair, source_sha: str, checkout: Path, *, allow_create: bool = True, authorize: Callable[[], object] | None = None, expected_documents: Mapping[int, str] | None = None, pin_initial: Callable[[str, str], None] | None = None
    ) -> WorkflowPrBinding | None:
        """Resume an attributable original publication without asking a model to recreate its bytes."""
        _sha(source_sha)
        product, spec = pair.implementation, pair.specification
        if (binding.purpose, binding.implementation_repository, binding.repository, binding.head_repository, binding.target_branch) != (
            WorkflowPrPurpose.SPECIFICATION.value,
            product.canonical_name,
            spec.canonical_name,
            spec.canonical_name,
            spec.target_branch,
        ):
            raise ValueError("Recorded repository pair conflicts with the specification binding")
        ledger = self.ledger_for(binding.repository)
        lock = lock_path(binding.repository, ledger.path, "specification-publication", binding.binding_id)
        ensure_lock_directory(lock)
        with file_lock(lock):
            active = ledger.get_active(binding.members[0], WorkflowPrPurpose.SPECIFICATION, implementation_repository=product.canonical_name)
            if active.disposition not in {WorkflowBindingDisposition.CONFIRMED, WorkflowBindingDisposition.RESERVED} or active.binding is None or active.binding.binding_id != binding.binding_id:
                raise RuntimeError("Specification reservation is no longer active")
            binding = active.binding
            if binding.pr_number is not None:
                _native_pr(self.github, binding, binding.pr_number)
                return binding
            owner, repo = binding.repository.split("/")
            api = self.github.api_for(binding.repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
            actual = api.repos.get(owner, repo)
            if actual.get("full_name") != spec.canonical_name or (spec.repository_id is not None and actual.get("id") != spec.repository_id):
                raise RuntimeError("Specification repository no longer matches the recorded pair")
            existing = self.github.find_pr_by_head_branch_strict(binding.repository, binding.head_ref)
            try:
                ref = api.git.get_ref(owner, repo, "heads/" + binding.head_ref)
            except Exception as exc:
                if _missing_ref(exc) and existing is None:
                    return None
                raise
            head = _sha(ref["object"]["sha"])
            target = _sha(api.git.get_ref(owner, repo, "heads/" + spec.target_branch)["object"]["sha"])
            _checkout_objects(checkout, binding.repository, head, target, github=self.github)
            _changed_paths(binding, checkout, target, head)
            commits = _git(checkout, "rev-list", "--first-parent", "--reverse", target + ".." + head).decode().splitlines()
            if not commits:
                raise RuntimeError("Specification branch has no attributable initial commit")
            first = commits[0]
            parents = _git(checkout, "show", "-s", "--format=%P", first).decode().split()
            if len(parents) != 1:
                raise RuntimeError("Original specification commit must have exactly one parent")
            _git(checkout, "merge-base", "--is-ancestor", parents[0], target)
            _changed_paths(binding, checkout, parents[0], first)
            docs = _documents_at(binding, checkout, first)
            if expected_documents is not None and docs != expected_documents:
                raise RuntimeError("Original specification publication differs from the registered amendment")
            if set(docs) != set(binding.members):
                raise RuntimeError("Original specification publication is missing a declared member document")
            headline, message = _message(binding, source_sha, _additions(docs))
            if _git(checkout, "show", "-s", "--format=%B", first).decode().rstrip("\n") != headline + "\n\n" + message:
                raise RuntimeError("Original planning commit does not match the recorded publication attempt and product source")
            number = existing["number"] if existing is not None else None
            if number is not None:
                _native_pr(self.github, binding, number)
            elif not allow_create:
                return None
            elif head != first:
                raise RuntimeError("Unpublished specification branch changed after its original commit")
            if pin_initial:
                pin_initial(binding.binding_id, first)
            return self._confirm_pr(binding, ledger, head, number, authorize)

    def previous_documents(self, binding: WorkflowPrBinding, checkout: Path, expected_head: str) -> dict[int, str]:
        """Read first-parent documents verbatim, including contracts needing repair."""
        self._current(binding, expected_head)
        _checkout_objects(checkout, binding.repository, expected_head, github=self.github)
        parents = _git(checkout, "show", "-s", "--format=%P", expected_head).decode().split()
        if not parents:
            raise RuntimeError("Specification candidate does not have a predecessor")
        parent = _sha(parents[0])
        _checkout_objects(checkout, binding.repository, parent, github=self.github)
        documents = _documents_at(binding, checkout, parent)
        self._current(binding, expected_head)
        return documents

    def _current(self, binding: WorkflowPrBinding, head: str, repository_id: int | None = None) -> tuple[int, str]:
        if binding.pr_number is None or binding.purpose != WorkflowPrPurpose.SPECIFICATION.value or binding.repository != binding.specification_repository:
            raise ValueError("Confirmed specification PR required")
        live = self.ledger_for(binding.repository).get_by_pr(binding.pr_number)
        if live.disposition is not WorkflowBindingDisposition.CONFIRMED or live.binding != binding:
            raise RuntimeError("Specification PR binding is no longer current")
        observed, base = _native_pr(self.github, binding, binding.pr_number, repository_id)
        if observed != _sha(head):
            raise RuntimeError("Specification PR head changed")
        return binding.pr_number, base

    def snapshot(self, binding: WorkflowPrBinding, checkout: Path, expected_head: str, *, repository_id: int | None = None) -> CandidateSnapshot:
        """Read the complete diff and every declared artifact from the two exact S commits."""
        _, base = self._current(binding, expected_head, repository_id)
        _checkout_objects(checkout, binding.repository, base, expected_head, github=self.github)
        changes = _changed_paths(binding, checkout, base, expected_head)
        artifacts = {}
        invalid: dict[int, str] = {}
        for number in binding.members:
            ref = SpecificationArtifactReference(binding.implementation_repository, binding.repository, number, expected_head, canonical_specification_path(number))
            if binding.publication_attempt.startswith("operator-amendment-") and int(_git(checkout, "cat-file", "-s", f"{expected_head}:{ref.path}")) > AMENDMENT_MAX_BYTES:
                raise CandidateScopeError("Amendment document exceeds 96 KiB")
            result = read_specification_artifact(checkout, binding.repository, ref)
            if not isinstance(result, SpecificationArtifactSuccess):
                if result.cause == "invalid_contract":
                    invalid[number] = f"Invalid candidate contract {ref.path}: {result.detail}"
                    continue
                if result.cause in {"artifact_missing", "artifact_not_document"}:
                    raise CandidateScopeError(f"Invalid candidate artifact {ref.path}: {result.detail}")
                raise RuntimeError(f"Could not verify candidate artifact {ref.path}: {result.cause}")
            artifacts[number] = result
        repair_inputs = {}
        if invalid:
            raw = _documents_at(binding, checkout, expected_head)
            repair_inputs = {number: raw[number] for number in invalid}
        if self._current(binding, expected_head, repository_id)[1] != base:
            raise RuntimeError("Specification PR target changed during candidate inspection")
        return CandidateSnapshot(expected_head, base, changes, artifacts, tuple(invalid.values()), repair_inputs)

    def is_own_finding(self, binding: WorkflowPrBinding, review: Mapping[str, object]) -> bool:
        """Identify this publisher's review without trusting human-copied markers."""
        head, body = review.get("commit_id"), review.get("body")
        if not isinstance(head, str) or not isinstance(body, str) or not body.startswith(f"<!-- specification-findings:{binding.binding_id}:{head} -->\n\n"):
            return False
        user = review.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str):
            return False
        return self.reviewer_for(binding.repository).get_identity().matches_login(login)

    @staticmethod
    def findings_body(binding: WorkflowPrBinding, expected_head: str, body: str) -> str:
        return f"<!-- specification-findings:{binding.binding_id}:{expected_head} -->\n\n{body}"

    def publish_findings(self, binding: WorkflowPrBinding, expected_head: str, body: str) -> int:
        """Reconcile or publish one authenticated COMMENT review pinned to the candidate commit."""
        number, _ = self._current(binding, expected_head)
        body = self.findings_body(binding, expected_head, body)
        reviewer = self.reviewer_for(binding.repository)
        lock = lock_path(binding.repository, self.ledger_for(binding.repository).path, "specification-publication", binding.binding_id)
        ensure_lock_directory(lock)
        with file_lock(lock):
            existing = reviewer.find_exact_pr_review(binding.repository, number, expected_head, body)
            if existing.success:
                return int(existing.event)
            if existing.reason != "Exact authenticated review was not found":
                raise RuntimeError(existing.reason)

            def authorize() -> bool:
                self._current(binding, expected_head)
                return True

            published = reviewer.publish_exact_pr_review(binding.repository, number, expected_head, body, authorize)
            if not published.success:
                raise RuntimeError(published.reason)
            return int(published.event)
