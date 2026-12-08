"""Publish and recover the single deletion PR for an ordered terminal work decision."""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .dispatch_claim_store import DispatchClaimStore, DispatchIdentity, DispatchOutcome, get_dispatch_claim_store
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .specification_artifact import canonical_specification_path
from .specification_candidate_publication import _checkout_objects, _git, _missing_ref, _sha
from .specification_repository import ResolvedSpecificationPair
from .specification_work_state import AdoptedRevision, TerminalDecision
from .util.gh_cache import GitHubClient
from .util.github_request_outcome import DeliveryCertainty, GitHubRequestError
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrPurpose


class CleanupPublicationPending(RuntimeError):
    """A reserved cleanup publication awaits authoritative readback."""


class CleanupPublicationConflict(ValueError):
    """Positive repository, role or Git evidence contradicts the requested cleanup."""


@dataclass(frozen=True)
class CleanupDeletion:
    parent_sha: str
    head_sha: str
    path: str
    blob_sha: str
    mode: str


def _branch(cleanup_id: str) -> str:
    return "auto-coder/cleanup/" + hashlib.sha256(cleanup_id.encode()).hexdigest()


def _message(binding: WorkflowPrBinding, adoption: AdoptedRevision) -> str:
    return f"Remove terminal specification for {binding.implementation_repository}#{adoption.issue_number}\n\nCleanup binding: {binding.binding_id}\nAdopted revision: {adoption.commit}\nPath: {adoption.path}"


class CleanupPublisher:
    def __init__(self, github: GitHubClient, checkout: Path, *, ledger_for: Callable[[str], WorkflowPrBindingRepository] = WorkflowPrBindingRepository, dispatch_claims: DispatchClaimStore | None = None) -> None:
        self.github = github
        self.checkout = checkout
        self.ledger_for = ledger_for
        self.dispatch_claims = dispatch_claims or get_dispatch_claim_store()

    @staticmethod
    def _inputs(pair: ResolvedSpecificationPair, terminal: TerminalDecision, adoption: AdoptedRevision, cleanup_id: str, parent_sha: str) -> None:
        p, s = pair.implementation, pair.specification
        _sha(parent_sha)
        _sha(adoption.commit)
        if (
            not cleanup_id.strip()
            or not terminal.request_id
            or terminal.kind not in {"delivered", "cancelled"}
            or pair != adoption.pair
            or p.canonical_name.casefold() == s.canonical_name.casefold()
            or p.repository_id is not None
            and p.repository_id == s.repository_id
            or (terminal.repository.casefold(), terminal.issue_number, terminal.adoption_id) != (p.canonical_name.casefold(), adoption.issue_number, adoption.adoption_id)
            or adoption.repository.casefold() != p.canonical_name.casefold()
            or adoption.specification_repository != s.canonical_name
            or adoption.path != canonical_specification_path(adoption.issue_number)
            or _branch(cleanup_id) == s.target_branch
        ):
            raise CleanupPublicationConflict("The terminal work, adopted artifact and fixed repository pair differ")

    def _ancestor(self, earlier: str, later: str) -> None:
        try:
            _git(self.checkout, "merge-base", "--is-ancestor", earlier, later)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:
                raise CleanupPublicationConflict("The recorded revision is outside the current specification history") from exc
            raise

    def owned_blob(self, adoption: AdoptedRevision, target_sha: str) -> tuple[str, str]:
        """Prove uninterrupted ownership of the historical regular blob through the requested commit."""
        repo, path = adoption.specification_repository, adoption.path
        if path != canonical_specification_path(adoption.issue_number) or repo != adoption.pair.specification.canonical_name:
            raise CleanupPublicationConflict("Invalid historical specification repository or canonical path")
        _checkout_objects(self.checkout, repo, adoption.commit, target_sha, github=self.github)
        self._ancestor(adoption.commit, target_sha)
        old = _git(self.checkout, "ls-tree", "-z", "--full-tree", adoption.commit, "--", path)
        current = _git(self.checkout, "ls-tree", "-z", "--full-tree", target_sha, "--", path)
        if not old or old != current:
            raise CleanupPublicationConflict("The target path differs from the last adopted file")
        meta, name = old.removesuffix(b"\0").split(b"\t", 1)
        mode, kind, blob = meta.decode("ascii").split()
        if name != path.encode() or mode not in {"100644", "100755"} or kind != "blob":
            raise CleanupPublicationConflict("The adopted path is not a regular specification file")
        if _git(self.checkout, "rev-list", "--first-parent", "--full-history", "-1", adoption.commit + ".." + target_sha, "--", path).strip():
            raise CleanupPublicationConflict("The adopted specification path was replaced after adoption")
        _git(self.checkout, "cat-file", "-e", _sha(blob) + "^{blob}")
        return mode, blob

    def validate_head(self, binding: WorkflowPrBinding, parent_sha: str, reviewed_head: str, adoption: AdoptedRevision) -> CleanupDeletion:
        s = adoption.pair.specification
        if (
            binding.purpose != WorkflowPrPurpose.CANCELLATION_CLEANUP.value
            or binding.members != (adoption.issue_number,)
            or binding.implementation_repository.casefold() != adoption.repository.casefold()
            or (binding.repository, binding.specification_repository, binding.head_repository, binding.target_branch, binding.specification_branch) != (s.canonical_name, s.canonical_name, s.canonical_name, s.target_branch, s.target_branch)
            or not binding.publication_attempt
            or binding.head_ref != _branch(binding.publication_attempt)
        ):
            raise CleanupPublicationConflict("The candidate does not belong to the terminal cleanup role")
        mode, blob = self.owned_blob(adoption, parent_sha)
        _checkout_objects(self.checkout, binding.repository, reviewed_head, github=self.github)
        parents = _git(self.checkout, "show", "-s", "--format=%P", reviewed_head).decode().split()
        changes = _git(self.checkout, "diff-tree", "-r", "--no-commit-id", "--no-renames", "--name-status", "-z", parent_sha, reviewed_head, "--")
        message = _git(self.checkout, "show", "-s", "--format=%B", reviewed_head).decode().rstrip("\n")
        if parents != [parent_sha] or changes != b"D\0" + adoption.path.encode() + b"\0" or message != _message(binding, adoption):
            raise CleanupPublicationConflict("Cleanup head lacks the exact registered parent, deletion or publication identity")
        return CleanupDeletion(parent_sha, reviewed_head, adoption.path, blob, mode)

    def _native_api(self, adoption: AdoptedRevision, permissions: dict[str, str]):
        s = adoption.pair.specification
        api = self.github.api_for(s.canonical_name, required_permissions=permissions, extra_headers={"Cache-Control": "no-cache"})
        repo = api.repos.get(*s.canonical_name.split("/"))
        if repo.get("full_name") != s.canonical_name or s.repository_id is not None and repo.get("id") != s.repository_id:
            raise CleanupPublicationConflict("Native repository differs from the registered specification target")
        return api

    @staticmethod
    def _active(ledger: WorkflowPrBindingRepository, adoption: AdoptedRevision) -> WorkflowPrBinding | None:
        result = ledger.get_active(adoption.issue_number, WorkflowPrPurpose.CANCELLATION_CLEANUP, implementation_repository=adoption.pair.implementation.canonical_name)
        if result.disposition is WorkflowBindingDisposition.NOT_FOUND:
            return None
        if result.disposition not in {WorkflowBindingDisposition.RESERVED, WorkflowBindingDisposition.CONFIRMED} or not result.binding:
            raise CleanupPublicationPending(result.diagnostic or "The cleanup binding is unavailable")
        return result.binding

    def _recover(self, binding: WorkflowPrBinding, ledger: WorkflowPrBindingRepository, adoption: AdoptedRevision, parent_sha: str, *, expected_number: int | None = None) -> WorkflowPrBinding | None:
        api = self._native_api(adoption, {"pull_requests": "read"})
        owner, name = binding.repository.split("/")
        number = binding.pr_number
        if number is None:
            # There must be exactly one possible PR on this reserved branch, including
            # a PR closed or merged before the create response reached the controller.
            found = api.pulls.list(owner, name, state="all", head=f"{owner}:{binding.head_ref}", per_page=2)
            if not isinstance(found, Sequence) or isinstance(found, (str, bytes)):
                raise CleanupPublicationPending("The all-state cleanup PR listing is incomplete")
            if not found:
                return None
            if len(found) > 1:
                raise CleanupPublicationConflict("Multiple native PRs use the reserved cleanup branch")
            number = found[0].get("number")
        if type(number) is not int or number < 1 or expected_number is not None and number != expected_number:
            raise CleanupPublicationConflict("The cleanup PR number is invalid")
        pr = self.github.get_pull_request_metadata_strict(binding.repository, number)
        base, head = pr["base"], pr["head"]
        repo_id = adoption.pair.specification.repository_id
        marker = f"<!-- cleanup-binding:{binding.binding_id} -->"
        if (
            (pr.get("number"), base["repo"]["full_name"], base["ref"], head["repo"]["full_name"], head["ref"]) != (number, binding.repository, binding.target_branch, binding.head_repository, binding.head_ref)
            or pr.get("state") not in {"open", "closed"}
            or type(pr.get("merged")) is not bool
            or pr["state"] == "open"
            and pr["merged"]
            or repo_id is not None
            and (base["repo"].get("id") != repo_id or head["repo"].get("id") != repo_id)
            or marker not in (pr.get("body") or "").splitlines()
        ):
            raise CleanupPublicationConflict("Native cleanup PR identity differs from its registered publication")
        self.validate_head(binding, parent_sha, _sha(head["sha"]), adoption)
        result = ledger.confirm(binding.binding_id, number, repository=binding.repository, target_branch=binding.target_branch, head_repository=binding.head_repository, head_ref=binding.head_ref)
        if result.disposition is not WorkflowBindingDisposition.CONFIRMED or not result.binding:
            raise CleanupPublicationPending(result.diagnostic or "Could not retain the cleanup PR identity")
        return result.binding

    def publication_for(self, pair: ResolvedSpecificationPair, terminal: TerminalDecision, adoption: AdoptedRevision, *, cleanup_id: str, parent_sha: str) -> WorkflowPrBinding | None:
        """Reconcile a possibly published PR, including after deletion of its remote branch."""
        self._inputs(pair, terminal, adoption, cleanup_id, parent_sha)
        ledger = self.ledger_for(pair.specification.canonical_name)
        binding = self._active(ledger, adoption)
        if binding is None:
            return None
        if binding.publication_attempt != cleanup_id:
            raise CleanupPublicationConflict("A different cleanup publication owns this work")
        result = self._recover(binding, ledger, adoption, parent_sha)
        if result is None:
            raise CleanupPublicationPending("Reserved cleanup PR is not yet observable")
        return result

    def _fresh_target(self, api, binding: WorkflowPrBinding, adoption: AdoptedRevision, parent_sha: str) -> None:
        owner, name = binding.repository.split("/")
        current = api.git.get_ref(owner, name, "heads/" + binding.target_branch)
        if current.get("ref") != "refs/heads/" + binding.target_branch or current["object"].get("type") != "commit":
            raise CleanupPublicationConflict("Native target ref does not identify the registered specification branch")
        tip = _sha(current["object"]["sha"])
        self.owned_blob(adoption, tip)
        self._ancestor(parent_sha, tip)

    def _deletion_tree(self, parent_sha: str, path: str) -> str:
        # A temporary index computes the exact intended tree, without reading
        # or modifying the index or working tree of the controller checkout.
        with TemporaryDirectory() as temporary:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index")}
            for command in (("read-tree", parent_sha), ("update-index", "--force-remove", "--", path), ("write-tree",)):
                result = subprocess.run(["git", "--no-replace-objects", *command], cwd=self.checkout, env=env, capture_output=True, check=True)
            return _sha(result.stdout.decode().strip())

    def _branch_head(self, binding: WorkflowPrBinding, adoption: AdoptedRevision, parent_sha: str, authorize: Callable[[], None]) -> str:
        api = self._native_api(adoption, {"contents": "write"})
        owner, name = binding.repository.split("/")
        branch = "refs/heads/" + binding.head_ref
        try:
            ref = api.git.get_ref(owner, name, "heads/" + binding.head_ref)
        except Exception as exc:
            if not _missing_ref(exc):
                raise
            self._fresh_target(api, binding, adoption, parent_sha)
            mode, _ = self.owned_blob(adoption, parent_sha)
            tree = _git(self.checkout, "rev-parse", parent_sha + "^{tree}").decode().strip()
            actor = self.github.get_authenticated_controller_identity(binding.repository)
            if not actor.login:
                raise CleanupPublicationPending("The cleanup commit author is unavailable")
            # Pin the identity and date so retrying object creation for this parent
            # under the same controller produces the same Git commit.
            date = _git(self.checkout, "show", "-s", "--format=%cI", parent_sha).decode().strip()
            user = {"name": actor.login, "email": actor.login + "@users.noreply.github.com", "date": date}
            authorize()
            planned = api.git.create_tree(owner, name, tree=[{"path": adoption.path, "type": "blob", "mode": mode, "sha": None}], base_tree=tree)
            intended_tree = self._deletion_tree(parent_sha, adoption.path)
            if _sha(planned["sha"]) != intended_tree:
                raise CleanupPublicationConflict("Native deletion tree differs from the single approved Git deletion")
            message = _message(binding, adoption)
            commit = api.git.create_commit(owner, name, message=message, tree=intended_tree, parents=[parent_sha], author=user, committer=user)
            head = _sha(commit["sha"])
            # A newly created dangling commit need not be fetchable over Git until
            # its ref exists. Verify its native object before publishing that ref.
            observed = api.git.get_commit(owner, name, head)
            if observed.get("sha") != head or observed["tree"]["sha"] != intended_tree or [parent["sha"] for parent in observed["parents"]] != [parent_sha] or observed["message"].rstrip("\n") != message:
                raise CleanupPublicationConflict("Native cleanup commit differs from the planned deletion")
            self._fresh_target(api, binding, adoption, parent_sha)
            authorize()
            # Native create-ref is exclusive. An existing ref is never force-updated.
            ref = api.git.create_ref(owner, name, ref=branch, sha=head)
        if ref.get("ref") != branch or ref["object"].get("type") != "commit":
            raise CleanupPublicationConflict("Native ref does not identify the registered cleanup branch")
        head = _sha(ref["object"]["sha"])
        self.validate_head(binding, parent_sha, head, adoption)
        return head

    def publish(self, pair: ResolvedSpecificationPair, terminal: TerminalDecision, adoption: AdoptedRevision, *, cleanup_id: str, parent_sha: str, authorize: Callable[[], None]) -> WorkflowPrBinding:
        self._inputs(pair, terminal, adoption, cleanup_id, parent_sha)
        repo = pair.specification.canonical_name
        ledger = self.ledger_for(repo)
        lock = lock_path(repo, ledger.path, "cleanup-publication", hashlib.sha256(cleanup_id.encode()).hexdigest())
        ensure_lock_directory(lock)
        with file_lock(lock):
            binding = self._active(ledger, adoption)
            if binding is None:
                authorize()
                reserved = ledger.reserve(
                    purpose=WorkflowPrPurpose.CANCELLATION_CLEANUP,
                    members=(adoption.issue_number,),
                    publication_attempt=cleanup_id,
                    implementation_repository=pair.implementation.canonical_name,
                    specification_repository=repo,
                    specification_branch=pair.specification.target_branch,
                    target_branch=pair.specification.target_branch,
                    head_repository=repo,
                    head_ref=_branch(cleanup_id),
                )
                if reserved.disposition not in {WorkflowBindingDisposition.RESERVED, WorkflowBindingDisposition.CONFIRMED} or not reserved.binding:
                    raise CleanupPublicationPending(reserved.diagnostic or "Could not reserve cleanup publication")
                binding = reserved.binding
            if binding.publication_attempt != cleanup_id:
                raise CleanupPublicationConflict("A different cleanup publication owns this work")
            recovered = self._recover(binding, ledger, adoption, parent_sha)
            if recovered:
                return recovered

            def check() -> None:
                authorize()
                if self._active(ledger, adoption) != binding:
                    raise CleanupPublicationConflict("The active cleanup publication changed")

            identity = DispatchIdentity(repo, adoption.issue_number, cleanup_id, "cleanup-pr:" + binding.binding_id)
            if self.dispatch_claims.get_outcome(identity) not in {None, DispatchOutcome.REJECTED}:
                raise CleanupPublicationPending("A possible cleanup PR create awaits native readback")
            self._branch_head(binding, adoption, parent_sha, check)
            api = self._native_api(adoption, {"contents": "read", "pull_requests": "write"})
            self._fresh_target(api, binding, adoption, parent_sha)
            check()
            claim = self.dispatch_claims.try_acquire_claim(identity)
            if not claim.acquired:
                raise CleanupPublicationPending("A possible cleanup PR create awaits native readback")
            owner, name = repo.split("/")
            work = f"{pair.implementation.canonical_name}#{adoption.issue_number}"
            body = f"<!-- cleanup-binding:{binding.binding_id} -->\n\nRemove the temporary specification for {work}.\n\n" f"Accepted specification PR: https://github.com/{repo}/pull/{adoption.pr_number}\n" f"Historical file: https://github.com/{repo}/blob/{adoption.commit}/{adoption.path}"
            try:
                created = api.pulls.create(owner, name, head=binding.head_ref, base=binding.target_branch, title=f"Remove terminal specification for {work}", body=body)
            except Exception as exc:
                definitive = isinstance(exc, GitHubRequestError) and (exc.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT or exc.status_code in (400, 401, 403, 404, 422, 429))
                self.dispatch_claims.record_outcome(identity, DispatchOutcome.REJECTED if definitive else DispatchOutcome.INDETERMINATE, claim.holder_id)
                raise CleanupPublicationPending("Cleanup PR creation awaits authoritative native readback") from exc
            self.dispatch_claims.record_outcome(identity, DispatchOutcome.ACCEPTED, claim.holder_id)
            # The server response is a hint; prove the PR independently from the
            # registered branch, marker and exact Git content before attaching its number.
            if not isinstance(created, Mapping) or type(created.get("number")) is not int or created["number"] <= 0:
                raise CleanupPublicationPending("Cleanup PR creation returned an incomplete response")
            confirmed = self._recover(binding, ledger, adoption, parent_sha, expected_number=created["number"])
            if not confirmed:
                raise CleanupPublicationPending("Created cleanup PR is not yet observable")
            return confirmed
