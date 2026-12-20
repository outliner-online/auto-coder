"""Explicit adopted Issue setup for tests of downstream provider and publication protocols."""

import base64
import hashlib
from dataclasses import dataclass

from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.managed_family import ManagedFamilyAuthority, ManagedFamilyStore
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.specification_candidate_state import CandidateIdentity, CandidateTicket
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, specification_pair_identity
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_managed_family import FamilyNative


def oid(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).hexdigest()


class AdmittedIssueNative(FamilyNative):
    """Expose the submitted native Issue and its immutable S tree to the real authorities."""

    def __init__(self, pair, n, delegate=None, document=None):
        super().__init__(pair, n)
        self.delegate = delegate
        self.document = document.encode() if document is not None else f"## Objective\nDeliver outcome {n}.\n\n## Requirements\nREQ-001: Deliver the agreed product outcome for Issue {n}.\n".encode()
        self.blob = oid("blob", self.document)
        self.directory = oid("tree", f"100644 {n}.md\0".encode() + bytes.fromhex(self.blob))
        self.root_tree = oid("tree", b"40000 changes\0" + bytes.fromhex(self.directory))
        self.commit = oid("commit", f"tree {self.root_tree}\n\nAdopt the reviewed contract\n".encode())
        self.number = n

    def __getattr__(self, name):
        if self.delegate is None:
            raise AttributeError(name)
        return getattr(self.delegate, name)

    def api_for(self, repo, **kwargs):
        if kwargs.get("required_permissions") != {"contents": "read"} and self.delegate is not None:
            return self.delegate.api_for(repo, **kwargs)
        api = super().api_for(repo, **kwargs)
        if repo == self.pair.specification.canonical_name:
            api.git.get_commit = lambda _o, _r, rev: {"sha": self.commit, "tree": {"sha": self.root_tree}} if rev == self.commit else {}
            api.git.get_tree = lambda _o, _r, tree: {
                "sha": tree,
                "truncated": False,
                "tree": [{"type": "tree", "mode": "040000", "path": "changes", "sha": self.directory}] if tree == self.root_tree else [{"type": "blob", "mode": "100644", "path": f"{self.number}.md", "sha": self.blob}],
            }
            api.git.get_blob = lambda _o, _r, _sha: {"sha": self.blob, "size": len(self.document), "encoding": "base64", "content": base64.b64encode(self.document).decode()}
        return api


@dataclass
class AdmittedIssue:
    github: AdmittedIssueNative
    pair: ResolvedSpecificationPair
    adoption: object

    def provider(self, attempt, backend="codex", provider="local"):
        repo = self.pair.implementation.canonical_name
        n = self.github.number
        guard = IssueDispatchGuard()
        identity = IssueAttemptIdentity(*repo.split("/"), n, attempt)
        claim = guard.inspect(identity, import_legacy=False) or guard.reserve(identity, CandidateHandoff(backend, provider), authorize_new_attempt=True)
        contract = ManagedImplementationContracts(self.github, dispatch_guard=guard).resolve_attempt(repo, n, attempt, incarnation=claim.claim_incarnation)
        return dict(managed_contract=contract, implementation_attempt=attempt, implementation_incarnation=claim.claim_incarnation)


def adopt_issue(repository, number, *, pair=None, delegate=None, document=None, native_id=None, amend=False):
    """Explicitly submit, review and atomically adopt a single test Issue."""
    pair = pair or ResolvedSpecificationPair(ResolvedRepositoryIdentity(repository, 1, "main"), ResolvedRepositoryIdentity("owner/specifications", 2, "main"), "owner/specifications")
    github = AdmittedIssueNative(pair, number, delegate, document)
    if native_id is not None:
        github.issues[number]["id"] = native_id
    work = WorkStateStore()
    plans = ManagedFamilyStore(work)
    plan = plans.for_issue(repository, number) or ManagedFamilyAuthority(github, store=plans).submit(repository, number, f"test-submission:{repository}:{number}", pair=pair, capture_submission=True)
    existing = work.work(repository, number).adopted
    if existing and (not amend or existing.commit == github.commit):
        assert existing.commit == github.commit and existing.pair == pair
        return AdmittedIssue(github, pair, existing)
    member = plan.member(number)
    s = pair.specification
    ledger = WorkflowPrBindingRepository(s.canonical_name)
    attempt = plan.group_attempt((number,))
    head = "test-spec-" + str(number)
    pr_number = number + 10000
    if existing:
        assert existing.pair == pair
        previous = work.specification(existing.adoption_id)
        ledger.retire(previous.binding.binding_id, superseded=True, prepared_binding=previous.binding)
        attempt = f"test-amendment:{number}:{github.commit}"
        head = f"{head}-{github.commit[:12]}"
        pr_number = existing.pr_number + 1
    reserved = ledger.reserve(
        target_branch=s.target_branch, head_repository=s.canonical_name, head_ref=head, purpose=WorkflowPrPurpose.SPECIFICATION, members=(number,), publication_attempt=attempt, implementation_repository=repository, specification_repository=s.canonical_name, specification_branch=s.target_branch
    )
    binding = ledger.confirm(reserved.binding.binding_id, pr_number, repository=s.canonical_name, target_branch=s.target_branch, head_repository=s.canonical_name, head_ref=head).binding
    work.register(binding, pair, {number: work.work(repository, number).generation})
    review = CandidateTicket(CandidateIdentity(binding.binding_id, specification_pair_identity(pair), s.canonical_name, binding.pr_number, github.commit, "a" * 40, "review", "receipt", ((number, member.objective, member.source_identity),), "review-input", "family-pass"), 1)
    work.authorize(binding.binding_id, review, {number: hashlib.sha256(github.document).hexdigest()})
    (adoption,) = work.adopt(binding.binding_id, review, github.commit)
    return AdmittedIssue(github, pair, adoption)


def invoke_adopted(function, *args, adopted_document=None, **kwargs):
    """Drive a downstream provider test with a real, already adopted Issue and execution claim."""
    import importlib
    import inspect
    from contextlib import ExitStack
    from types import SimpleNamespace
    from unittest.mock import patch

    bound = inspect.signature(function).bind_partial(*args, **kwargs)
    values = bound.arguments
    requested = values.get("specification_pair")
    repository = values["repo_name"]
    n = int(values["issue_data"]["number"])
    config = values["config"]
    base = values.get("base_branch") or config.MAIN_BRANCH
    existing = WorkStateStore().work(repository, n).adopted
    if existing is not None and requested is None:
        requested = existing.pair
    if requested is None:
        spec = "owner/specifications"
        branch = config.SPECIFICATION_TARGET_BRANCH if isinstance(config.SPECIFICATION_TARGET_BRANCH, str) else "main"
        requested = ResolvedSpecificationPair(ResolvedRepositoryIdentity(repository, 1, base), ResolvedRepositoryIdentity(spec, 2, branch), spec)
    admitted = adopt_issue(repository, n, pair=requested, delegate=values["github_client"], document=adopted_document)
    values["github_client"] = admitted.github
    name = function.__name__
    original_github = admitted.github.delegate
    if name in {"_process_issue_codex_cloud_mode", "_process_issue_claude_routine_mode", "_apply_issue_actions_directly", "_take_issue_actions", "_create_pr_for_issue"}:
        current_attempt = values.get("implementation_attempt") or (values["retry_authority"].attempt_id if values.get("retry_authority") else "direct-provider")
        provider = {"_process_issue_claude_routine_mode": "claude-routine", "_process_issue_codex_cloud_mode": "codex-cloud"}.get(name, "local")
        values.update(admitted.provider(current_attempt, values.get("backend_name") or "codex", provider))
        target_module = importlib.import_module(function.__module__)
        contract_module = importlib.import_module(target_module.__package__ + ".managed_implementation_contract")
        values["managed_contract"] = contract_module.ManagedImplementationContracts(admitted.github).current(repository, n)
        if "specification_pair" in inspect.signature(function).parameters:
            values["specification_pair"] = values["managed_contract"].adoption.pair
    if name == "_create_pr_for_issue":
        pair = admitted.pair
        reserved = WorkflowPrBindingRepository(repository).reserve(
            target_branch=values["base_branch"],
            head_repository=repository,
            head_ref=values["work_branch"],
            purpose=WorkflowPrPurpose.IMPLEMENTATION,
            members=(n,),
            publication_attempt=values.get("publication_attempt") or current_attempt,
            implementation_repository=repository,
            specification_repository=pair.specification.canonical_name,
            specification_branch=pair.specification.target_branch,
        )
        assert reserved.binding is not None
    with ExitStack() as patching:
        from auto_coder.util.gh_cache import GitHubClient

        if isinstance(original_github, GitHubClient) and type(original_github).__module__.startswith("auto_coder"):
            native = AdmittedIssueNative(admitted.pair, n, document=adopted_document)
            patching.enter_context(patch("auto_coder.util.gh_cache.create_controller_client", side_effect=lambda repo, **_: native if repo == admitted.pair.specification.canonical_name else original_github))
            original_api = original_github.api_for
            patching.enter_context(patch.object(original_github, "api_for", side_effect=lambda repo, **kw: native.api_for(repo, **kw) if kw.get("required_permissions") == {"contents": "read"} else original_api(repo, **kw)))
            for method in ("invalidate_issue_reads_for_adjudication", "get_issue_dispatch_snapshot_strict", "get_parent_issue_details_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict"):
                patching.enter_context(patch.object(original_github, method, side_effect=getattr(native, method)))
            values["github_client"] = original_github
        if name in {"_apply_issue_actions_directly", "_take_issue_actions"}:
            command = target_module.cmd.run_command

            def run(args, *positional, **kwargs):
                if args == ["git", "remote", "get-url", "origin"]:
                    return SimpleNamespace(success=True, stdout=f"https://github.com/{repository}.git", stderr="", returncode=0)
                return command(args, *positional, **kwargs)

            patching.enter_context(patch.object(target_module.cmd, "run_command", side_effect=run))
        return function(*bound.args, **bound.kwargs)


def admitted_cloud_publication(monkeypatch, github, data, run, *, attempt=None, document=None):
    """Seed the accepted, role-bound Issue task consumed by a native PR repair test."""
    from dataclasses import replace

    from auto_coder.cloud_run import CloudRunRepository
    from auto_coder.util.gh_cache import GitHubClient

    repo = run.repo_name
    branch = data["base"]["ref"]
    product = data["base"]["repo"]
    product["full_name"] = repo
    spec = repo.split("/")[0] + "/specifications"
    pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity(repo, product["id"], branch), ResolvedRepositoryIdentity(spec, 92, "main"), spec)
    admitted = adopt_issue(repo, run.issue_number, pair=pair, document=document)
    ticket = admitted.provider(attempt or str(run.attempt), run.backend_name, "codex-cloud")
    for method in ("api_for", "get_parent_issue_details_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict", "get_issue_dispatch_snapshot_strict"):
        getattr(github, method).side_effect = getattr(admitted.github, method)
    monkeypatch.setattr(GitHubClient, "get_instance", staticmethod(lambda: github))
    run = replace(run, base_branch=branch, adoption_id=admitted.adoption.adoption_id, implementation_attempt=ticket["implementation_attempt"], implementation_incarnation=ticket["implementation_incarnation"], specification_repository=spec, specification_branch="main")
    ledger = WorkflowPrBindingRepository(repo)
    reserved = ledger.reserve(
        target_branch=branch,
        head_repository=repo,
        head_ref=run.publication_head_ref,
        purpose=WorkflowPrPurpose.IMPLEMENTATION,
        members=(run.issue_number,),
        publication_attempt=f"codex-cloud:{run.issue_number}:{run.attempt}:{run.launch_identity}",
        implementation_repository=repo,
        specification_repository=spec,
        specification_branch="main",
    )
    binding = ledger.confirm(reserved.binding.binding_id, data["number"], repository=repo, target_branch=branch, head_repository=repo, head_ref=run.publication_head_ref).binding
    WorkStateStore().retain_implementation_binding(binding)
    CloudRunRepository(repo).save(run)
    return run


def admitted_cloud_run(run, *, pair=None, attempt=None, monkeypatch=None, native_id=None, destination=None):
    from dataclasses import replace

    repo = run.repo_name
    if pair is None and run.specification_repository:
        product = ResolvedRepositoryIdentity(repo, 1, run.base_branch or "main")
        specification = ResolvedRepositoryIdentity(run.specification_repository, 2, run.specification_branch or "main")
        pair = ResolvedSpecificationPair(product, specification, specification.canonical_name)
    admitted = adopt_issue(repo, run.issue_number, pair=pair, native_id=native_id)
    if monkeypatch is not None:
        from auto_coder.util.gh_cache import GitHubClient

        monkeypatch.setattr(GitHubClient, "get_instance", staticmethod(lambda: admitted.github))
    ticket = admitted.provider(attempt or str(run.attempt), run.backend_name, "codex-cloud")
    launch = run.launch_identity or f"attempt-{run.attempt}"
    head = run.publication_head_ref or f"issue-{run.issue_number}-attempt-{run.attempt}-codex-cloud"
    branch = destination or admitted.pair.implementation.target_branch
    spec = admitted.pair.specification
    reserved = WorkflowPrBindingRepository(repo).reserve(
        target_branch=branch,
        head_repository=repo,
        head_ref=head,
        purpose=WorkflowPrPurpose.IMPLEMENTATION,
        members=(run.issue_number,),
        publication_attempt=f"codex-cloud:{run.issue_number}:{run.attempt}:{launch}",
        implementation_repository=repo,
        specification_repository=spec.canonical_name,
        specification_branch=spec.target_branch,
    )
    assert reserved.binding is not None
    return admitted.github, replace(
        run,
        launch_identity=launch,
        publication_head_ref=head,
        publication_head_repository=repo,
        base_branch=branch,
        specification_repository=spec.canonical_name,
        specification_branch=spec.target_branch,
        adoption_id=admitted.adoption.adoption_id,
        implementation_attempt=ticket["implementation_attempt"],
        implementation_incarnation=ticket["implementation_incarnation"],
    )


def use_adopted_engine_issue(engine, candidate):
    repository = "owner/repo"
    number = candidate.data["number"]
    admitted = adopt_issue(repository, number, delegate=engine.github)
    snapshot = admitted.github.issues[number]
    snapshot["labels"] = candidate.data.get("labels", [])
    candidate.data.update(snapshot)
    engine.github = admitted.github
    return admitted
