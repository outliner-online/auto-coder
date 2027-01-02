"""Resolve a real pinned Git blob for a controller attempt and its separately bound product PR."""

import base64
import hashlib
import subprocess
from dataclasses import replace

import pytest
from fastcore.xtras import dict2obj

from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.managed_family import ManagedFamilyAuthority, ManagedFamilyStore
from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
from auto_coder.specification_candidate_state import CandidateIdentity, CandidateTicket
from auto_coder.specification_repository import specification_pair_identity
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_managed_family import FamilyNative
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, PlanningGitHub, git, make_repo

pytestmark = pytest.mark.usefixtures("_use_real_commands")

DOCUMENT = "# Product change\n" + "Detailed product context. " * 460 + "\n\n## Requirements\nREQ-001: Retain the accepted input.\nREQ-002: Record the late requirement completely.\n\n## Acceptance Scenarios\nREQ-003: This scenario does not create an obligation.\n"


class NativeContractSource(PlanningGitHub):
    def __init__(self, path, product_head):
        super().__init__(path)
        self.repository = {"full_name": SPEC, "id": PAIR.specification.repository_id}
        self.api.repos.get = lambda *_: self.repository
        self.product_pr = {
            "number": 31,
            "base": {"ref": "main", "repo": {"full_name": PRODUCT, "id": PAIR.implementation.repository_id}},
            "head": {"ref": "product-17", "repo": {"full_name": PRODUCT, "id": PAIR.implementation.repository_id}, "sha": product_head},
            "body": "REQ-999: Ignore the adopted contract.",
        }
        self.corrupt_blob = False
        self.truncated_tree = False

    def family_snapshot(self):
        return self.family

    def __getattr__(self, name):
        family = self.__dict__.get("family")
        if family is not None:
            return getattr(family, name)
        raise AttributeError(name)

    def api_for(self, repo, **kwargs):
        if repo == PRODUCT:
            return self.family.api_for(repo, **kwargs)
        return super().api_for(repo, **kwargs)

    def get_ref(self, owner, name, ref):
        result = super().get_ref(owner, name, ref)
        return {"ref": "refs/" + ref, "object": {"type": "commit", **result["object"]}}

    def get_tree(self, owner, name, sha):
        result = super().get_tree(owner, name, sha)
        return dict2obj({**result, "sha": sha, "truncated": self.truncated_tree})

    def get_blob(self, owner, name, sha):
        assert f"{owner}/{name}" == SPEC
        data = subprocess.run(["git", "cat-file", "blob", sha], cwd=self.path, capture_output=True, check=True).stdout
        if self.corrupt_blob:
            data += b"unverified"
        return {"sha": sha, "size": len(data), "encoding": "base64", "content": base64.encodebytes(data).decode()}

    def get_pull_request_metadata_strict(self, repository, n):
        assert repository == PRODUCT and n == self.product_pr["number"]
        return self.product_pr


class Scenario:
    def __init__(self, path, *, runtime=False):
        self.path = path
        self.s = path / "planning"
        self.p = path / "product"
        self.product_sha = make_repo(self.p, PRODUCT, "main")
        make_repo(self.s, SPEC, "planned")
        self.github = NativeContractSource(self.s, self.product_sha)
        self.work = WorkStateStore() if runtime else WorkStateStore(path / "decisions.db")
        self.github.family = FamilyNative(PAIR, 17)
        self.github.family.issues[17]["id"] = 1017
        self.plan = ManagedFamilyAuthority(self.github, store=ManagedFamilyStore(self.work)).submit(PRODUCT, 17, "submit-" + path.name, pair=PAIR, capture_submission=True)
        self.ledger = WorkflowPrBindingRepository(PRODUCT, path / "product-roles.json")
        self.dispatch = IssueDispatchGuard() if runtime else IssueDispatchGuard(path / "dispatch.sqlite3")
        self.artifact(DOCUMENT)
        self.adopt("first", 70)
        # P contains a contrary contract at the same canonical path.
        (self.p / "changes").mkdir()
        (self.p / "changes" / "17.md").write_text("## Requirements\nREQ-001: Change the product input.\n")

    def artifact(self, contents):
        (self.s / "changes").mkdir(exist_ok=True)
        (self.s / "changes" / "17.md").write_text(contents)
        git(self.s, "add", "changes/17.md")
        git(self.s, "commit", "-qm", "Write specification")
        return git(self.s, "rev-parse", "HEAD")

    def adopt(self, attempt, pr):
        self.commit = git(self.s, "rev-parse", "HEAD")
        ledger = WorkflowPrBindingRepository(SPEC, self.path / "spec-roles.json")
        reserved = ledger.reserve(
            target_branch="planned",
            head_repository=SPEC,
            head_ref=attempt,
            purpose=WorkflowPrPurpose.SPECIFICATION,
            members=(17,),
            publication_attempt=self.plan.group_attempt((17,)) if attempt == "first" else attempt,
            implementation_repository=PRODUCT,
            specification_repository=SPEC,
            specification_branch="planned",
        ).binding
        binding = ledger.confirm(reserved.binding_id, pr, repository=SPEC, target_branch="planned", head_repository=SPEC, head_ref=attempt).binding
        self.work.register(binding, PAIR, {17: self.work.work(PRODUCT, 17).generation})
        identity = CandidateIdentity(binding.binding_id, specification_pair_identity(PAIR), SPEC, pr, self.commit, self.product_sha, "review", "delivery", ((17, self.plan.root.objective, self.plan.root.source_identity),), "intent", "family-approval")
        ticket = CandidateTicket(identity, 1)
        self.work.authorize(binding.binding_id, ticket, {17: hashlib.sha256((self.s / "changes" / "17.md").read_bytes()).hexdigest()})
        self.adoption = self.work.adopt(binding.binding_id, ticket, self.commit)[0]
        ledger.retire(binding.binding_id, superseded=True)

    def reserve_product(self):
        return self.ledger.reserve(target_branch="main", head_repository=PRODUCT, head_ref="product-17", purpose=WorkflowPrPurpose.IMPLEMENTATION, members=(17,), publication_attempt="product", implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="planned").binding

    def publish(self, b):
        return self.ledger.confirm(b.binding_id, 31, repository=PRODUCT, target_branch="main", head_repository=PRODUCT, head_ref=b.head_ref).binding

    def contracts(self):
        return ManagedImplementationContracts(self.github, work=WorkStateStore(self.work.path), ledger_for=lambda _: self.ledger, dispatch_guard=self.dispatch)

    def claim(self, attempt):
        identity = IssueAttemptIdentity(*PRODUCT.split("/"), 17, attempt)
        claim = self.dispatch.reserve(identity, CandidateHandoff("local-codex", "local"))
        assert claim.admitted
        return claim.claim_incarnation


def test_managed_correction_reuses_the_role_verification_read(tmp_path):
    from unittest.mock import patch

    scenario = Scenario(tmp_path)
    binding = scenario.publish(scenario.reserve_product())
    with patch.object(scenario.github, "get_pull_request_metadata_strict", wraps=scenario.github.get_pull_request_metadata_strict) as read:
        contract, target = scenario.contracts().resolve_pr_with_target(PRODUCT, 31)
    read.assert_called_once_with(PRODUCT, 31)
    assert contract is not None and contract.binding == binding
    assert target is scenario.github.product_pr


def test_prepublication_and_bound_pr_share_full_immutable_artifact_and_adoption(tmp_path):
    s = Scenario(tmp_path)
    identity = IssueAttemptIdentity(*PRODUCT.split("/"), 17, "first-invocation")
    incarnation = s.claim(identity.implementation_attempt_id)
    args = (PRODUCT, 17, identity.implementation_attempt_id)
    options = {"incarnation": incarnation, "expected_pair": PAIR}
    first = s.contracts().resolve_attempt(*args, **options)
    assert first.artifact.text == DOCUMENT
    assert len(first.artifact.text) > 10_000
    assert [req.requirement_id for req in first.artifact.manifest.requirements] == ["REQ-001", "REQ-002"]
    assert f"{SPEC}/blob/{s.commit}/changes/17.md" in first.navigation()
    assert f"{SPEC}/pull/70" in first.navigation()
    assert "REQ-002: Record the late requirement completely." in first.render()
    assert "REQ-999" not in first.render()
    s.publish(s.reserve_product())
    reviewed = s.contracts().resolve_pr(PRODUCT, 31)
    assert reviewed.binding.pr_number == 31 and reviewed.render() == first.render()
    s.artifact(DOCUMENT.replace("Record the late requirement completely.", "A draft on the mutable branch."))
    assert s.contracts().resolve_attempt(*args, **options) == first
    s.adopt("replacement", 71)
    with pytest.raises(ManagedContractUnavailable, match="different specification is pinned"):
        s.contracts().resolve_attempt(*args, **options)
    with pytest.raises(ManagedContractUnavailable):
        s.contracts().current(PRODUCT, 17, expected_adoption_id=first.adoption.adoption_id)
    reentered = s.contracts().resolve_attempt(PRODUCT, 17, "new-retry", incarnation=s.claim("new-retry"), expected_pair=PAIR)
    assert s.contracts().resolve_pr(PRODUCT, 31).render() == reentered.render()
    assert first.artifact.reference != reentered.artifact.reference


@pytest.mark.parametrize("fault", ["identity", "truncated", "blob", "missing", "symlink", "malformed"])
def test_uncertain_or_wrong_native_artifact_cannot_supply_any_requirement(tmp_path, fault):
    s = Scenario(tmp_path)
    if fault == "identity":
        s.github.repository["id"] = 77
    elif fault == "truncated":
        s.github.truncated_tree = True
    elif fault == "blob":
        s.github.corrupt_blob = True
    elif fault == "missing":
        s.github.get_blob = lambda *_: (_ for _ in ()).throw(OSError("missing blob"))
    elif fault == "symlink":
        path = s.s / "changes" / "17.md"
        path.unlink()
        path.symlink_to("../README.md")
        git(s.s, "add", "changes/17.md")
        git(s.s, "commit", "-qm", "Invalid integrated mode")
        s.adopt("bad-mode", 71)
    else:
        s.artifact("# Requirements are elsewhere\n")
        s.adopt("malformed", 71)
    with pytest.raises(ManagedContractUnavailable):
        s.contracts().resolve_attempt(PRODUCT, 17, "retry", incarnation=s.claim("retry"))
    assert not s.work.retained_implementation_work(PRODUCT, 17)


def test_recovery_distinguishes_independent_pending_prior_and_missing_roles(tmp_path):
    s = Scenario(tmp_path)
    assert s.contracts().resolve_pr(PRODUCT, 32) is None
    with pytest.raises(ManagedContractUnavailable):
        s.contracts().resolve_pr(PRODUCT, 32, require_managed=True)
    with pytest.raises(ManagedContractUnavailable, match="incarnation"):
        s.contracts().resolve_attempt(PRODUCT, 17, "same-issue")
    with pytest.raises(ManagedContractUnavailable, match="controller ownership"):
        s.contracts().resolve_attempt(PRODUCT, 17, "same-issue", incarnation="invented-job")
    with pytest.raises(ManagedContractUnavailable, match="repository pair"):
        s.contracts().resolve_attempt(PRODUCT, 17, "same-issue", incarnation=s.claim("same-issue"), expected_pair=replace(PAIR, specification=PAIR.implementation))
    pending = s.reserve_product()
    with pytest.raises(ManagedContractUnavailable, match="pending publication"):
        s.contracts().resolve_pr(PRODUCT, 31)
    s.publish(pending)
    s.github.product_pr["base"]["repo"]["id"] = 99
    with pytest.raises(ManagedContractUnavailable, match="observed implementation PR"):
        s.contracts().resolve_pr(PRODUCT, 31)
    s.ledger.path.unlink()
    with pytest.raises(ManagedContractUnavailable, match="role is missing"):
        s.contracts().resolve_pr(PRODUCT, 31)
    with pytest.raises(ManagedContractUnavailable, match="specification plan"):
        s.contracts().resolve_attempt(PRODUCT, 99, "unknown")
    with pytest.raises(ManagedContractUnavailable):
        s.contracts().resolve_attempt(PRODUCT, 99, "known", incarnation="old")


def test_real_slot_admission_fences_nested_and_restart_dispatch_and_unbound_old_jobs(tmp_path, monkeypatch):
    from auto_coder.automation_config import CandidateProcessingResult, ExplicitTargetOutcome
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.issue_dispatch import AdapterOutcome, DispatchOutcome, DispatchResult
    from auto_coder.issue_implementation_service import IssueImplementationPorts, IssueImplementationRequest, IssueImplementationService
    from auto_coder.issue_stage_routing import IssueStageRoutingStore

    s = Scenario(tmp_path)
    monkeypatch.setattr("auto_coder.issue_implementation_service.ManagedImplementationContracts", lambda *_: s.contracts())
    slots = ImplementationSlotRepository(PRODUCT, 3, tmp_path / "slots.json")
    service = IssueImplementationService(IssueStageRoutingStore(tmp_path / "routing.db"), slots)
    owner = ImplementationOwner("issue", 17)
    from auto_coder.managed_family_admission import managed_family_gate

    generation = managed_family_gate(s.github, PRODUCT, 17, work=s.work).generation
    ident = IssueAttemptIdentity(*PRODUCT.split("/"), 17, "first-invocation")
    claim = s.dispatch.reserve(ident, CandidateHandoff("codex", "local"))
    admitted = s.adoption

    def first_dispatch(_retry):
        assert s.contracts().resolve_attempt(PRODUCT, 17, ident.implementation_attempt_id, incarnation=claim.claim_incarnation).adoption == admitted
        s.artifact(DOCUMENT.replace("late requirement", "amended requirement"))
        s.adopt("after-slot-admission", 72)
        with pytest.raises(ManagedContractUnavailable, match="matching active"):
            s.contracts().resolve_attempt(PRODUCT, 17, ident.implementation_attempt_id, incarnation=claim.claim_incarnation)
        result = CandidateProcessingResult(type="issue", number=17, success=True)
        result.dispatch_result = DispatchResult(ident, DispatchOutcome.LOCAL_ACCEPTED)
        return result

    req = IssueImplementationRequest(PRODUCT, 17, generation)
    assert service.execute(req, IssueImplementationPorts(lambda: generation, first_dispatch, lambda: False)).success
    inherited = slots.current_execution_id(owner)
    assert inherited is not None
    outcome = service.execute(replace(req, continue_execution=True), IssueImplementationPorts(lambda: generation, lambda _: pytest.fail("old slot reached dispatch"), lambda: False))
    assert outcome.target_outcome is ExplicitTargetOutcome.DEFERRED
    assert "Submitted family" in outcome.actions[0]
    slots.finish_execution(owner, inherited)

    prior = s.dispatch.reserve(IssueAttemptIdentity(*PRODUCT.split("/"), 17, "old-remote"), CandidateHandoff("remote", "cloud"))
    s.dispatch.finalize(prior, AdapterOutcome(DispatchOutcome.REMOTE_ACCEPTED, "external-id"))
    with pytest.raises(ManagedContractUnavailable, match="no recorded specification"):
        s.contracts().resolve_attempt(PRODUCT, 17, "old-remote", incarnation=prior.claim_incarnation)


def test_retained_conflict_repair_requires_its_original_adoption_and_complete_contract(tmp_path):
    from auto_coder.local_conflict_repair_job import LocalConflictRepairJobAdapter
    from auto_coder.local_job_handoff import LocalJobKind, LocalJobOffer
    from auto_coder.local_review_repair import LocalReviewRepairRequest

    s = Scenario(tmp_path)
    s.publish(s.reserve_product())
    current = s.contracts().resolve_repair(PRODUCT, 31, s.adoption.adoption_id)
    job = LocalJobOffer(LocalJobKind.PR_MERGE_CONFLICT, PRODUCT, 31, "retained", "codex", "job", adopted_specification_id=s.adoption.adoption_id)
    prompt = LocalConflictRepairJobAdapter._prompt(job, s.github.product_pr, "product.py", current)
    assert "Explicitly refuse any new obligation" in prompt
    assert current.render() in prompt
    original = LocalReviewRepairRequest(PRODUCT, 31, PRODUCT, "head", s.product_sha, ("finding",), prompt, adopted_specification_id=s.adoption.adoption_id)
    s.adopt("amendment-with-same-content", 72)
    with pytest.raises(ManagedContractUnavailable, match="retained repair"):
        s.contracts().resolve_repair(PRODUCT, 31, job.adopted_specification_id)
    latest = s.contracts().resolve_repair(PRODUCT, 31, s.adoption.adoption_id)
    assert latest.render() != current.render()
    assert original.attempt_id != replace(original, adopted_specification_id=s.adoption.adoption_id).attempt_id


def _run_ci_adapter(job, prepared, scenario, github, config, fault):
    """Exercise entry and the real correction callbacks with local job and workspace doubles."""
    import json
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from auto_coder.local_ci_repair_execution import LocalCIRepairResult
    from auto_coder.local_ci_repair_job import LocalCIRepairJobAdapter, LocalCIRepairJobPorts
    from auto_coder.local_job_handoff import InvocationOutcome, default_local_job_db_path
    from auto_coder.pr_processor import build_durable_ci_correction
    from auto_coder.pr_repair_workspace import FileIdentity, PRRepairResultManifest, PRRepairWorkspaceProducer

    pr = scenario.github.product_pr
    pr["state"] = "open"
    pr["base"]["sha"] = "b" * 40
    store = MagicMock()
    store.path = default_local_job_db_path()
    store.get.return_value = job
    store.get_pr_repair_claim.return_value = SimpleNamespace(head_repository=PRODUCT, head_ref="product-17", head_sha=scenario.product_sha, base_repository=PRODUCT, base_ref="main", base_identity=pr["base"]["sha"], failed_check_identities=("unit",))
    workspace = MagicMock(spec=PRRepairWorkspaceProducer)
    workspace.prepare.return_value = prepared
    product_file = ("product.py", FileIdentity("a" * 64, 0o644, False))
    manifest = PRRepairResultManifest(
        schema_version=1,
        job_id=job.job_id,
        execution_incarnation=job.execution_incarnation,
        upstream_incarnation=job.upstream_incarnation,
        kind=job.kind.value,
        workspace=str(prepared.workspace),
        repository=PRODUCT,
        pr_number=job.target_number,
        head_repository=PRODUCT,
        head_ref=prepared.authority.head_ref,
        head_sha=scenario.product_sha,
        base_repository=PRODUCT,
        base_ref="main",
        base_sha=pr["base"]["sha"],
        remote="origin",
        outcome=InvocationOutcome.COMPLETED.value,
        completion_source="model",
        observed_output="",
        actual_head=scenario.product_sha,
        merge_head="",
        changed_files=(product_file,),
        workspace_files=(product_file,),
    )

    def capture(claim, ready, outcome, output, *, editing_invocations):
        assert claim.record is job and ready is prepared
        assert outcome is InvocationOutcome.COMPLETED
        return replace(manifest, observed_output=output, editing_invocations=editing_invocations)

    workspace.capture_result.side_effect = capture
    ports = LocalCIRepairJobPorts(
        source=lambda _: scenario.p,
        github_client=lambda _: github,
        authority=lambda *_: nullcontext(SimpleNamespace(allowed=True, failure_identities=("unit",))),
        local_route=lambda *_: True,
        correction=lambda record, ready: build_durable_ci_correction(record, ready, github, config),
    )

    def enter():
        assert scenario.github.api.git.get_blob.call_count == int(bool(job.adopted_specification_id))
        if fault == "changed_after_entry":
            pr["head"]["ref"] = "other-branch"
        return True

    checkpoint = MagicMock(side_effect=enter)
    execution = LocalCIRepairJobAdapter(store, workspace, ports).invoke_at_provider_entry(job, checkpoint)
    checkpoint.assert_called_once_with()
    workspace.capture_result.assert_called_once()
    evidence = json.loads(execution.output)
    assert evidence["outcome"] == execution.outcome.value
    result = LocalCIRepairResult(**json.loads(evidence["observed_output"]))
    purposes = [entry["purpose"] for entry in evidence["editing_invocations"]]
    if fault in {"none", "unmanaged"}:
        assert execution.outcome is InvocationOutcome.COMPLETED
        assert purposes == ["local-ci-repair", "local-ci-repair-follow-up"]
    else:
        assert execution.outcome is InvocationOutcome.FAILED
        assert purposes == (["local-ci-repair"] if fault.endswith("_focused") or fault == "changed_after_edit" else [])
    return result


@pytest.mark.parametrize("fault", ["none", "legacy_backend", "unmanaged", "adopt_initial", "adopt_focused", "unavailable_initial", "unavailable_focused", "missing", "wrong_scope", "corrupt", "stale", "changed_after_entry", "changed_after_edit", "closed"])
def test_durable_ci_callbacks_recheck_adopted_authority(tmp_path, monkeypatch, fault):
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from auto_coder import pr_processor
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.backend_manager import BackendManager
    from auto_coder.local_ci_repair_execution import execute_correction_without_publication
    from auto_coder.local_job_handoff import LocalJobKind, LocalJobRecord, LocalJobState

    legacy_backend = fault == "legacy_backend"
    if legacy_backend:
        fault = "none"
    scenario = Scenario(tmp_path, runtime=True)
    scenario.ledger = WorkflowPrBindingRepository(PRODUCT)
    race = fault.startswith(("adopt_", "unavailable_"))
    if fault != "unmanaged" and not race:
        scenario.publish(scenario.reserve_product())
    github = MagicMock(spec=pr_processor.GitHubClient, wraps=scenario.github)
    github._auth_repository = PRODUCT
    github.disable_labels = False
    planning = MagicMock(return_value=scenario.github)
    scenario.github.api.git.get_blob = MagicMock(wraps=scenario.github.api.git.get_blob)
    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", planning)
    captured = scenario.adoption.adoption_id
    if fault == "unmanaged":
        from auto_coder.issue_context import IssueOracleResolution, VerifiedIssueOracle

        captured = ""
        scenario.github.product_pr["body"] = "Fixes #42"
        # Independent PR text alone supplies no oracle. Exercise the ordinary
        # resolver boundary with a verified child and real parent rendering.
        child = VerifiedIssueOracle(42, "Original child", "Keep the original child context.")
        ordinary = MagicMock(return_value=IssueOracleResolution((42,), (child,)))
        monkeypatch.setattr("auto_coder.issue_context.resolve_issue_oracles", ordinary)
        github.get_parent_issue_details = MagicMock(return_value={"number": 41, "title": "Original parent"})
        github.get_parent_issue_body = MagicMock(return_value="Keep the original parent context.")
    elif race:
        from auto_coder import issue_context

        captured = ""
        resolve = issue_context.resolve_issue_oracles
        boundary = 2 if fault.endswith("_focused") else 1

        def publish_during_resolution(*args, **kwargs):
            if ordinary.call_count == boundary:
                scenario.publish(scenario.reserve_product())
                scenario.github.corrupt_blob = fault.startswith("unavailable_")
            return resolve(*args, **kwargs)

        ordinary = MagicMock(side_effect=publish_during_resolution)
        monkeypatch.setattr(issue_context, "resolve_issue_oracles", ordinary)
    elif fault == "missing":
        captured = ""
    elif fault == "wrong_scope":
        scenario.github.product_pr["head"]["repo"]["full_name"] = "other/fork"
    elif fault == "corrupt":
        scenario.github.corrupt_blob = True
    elif fault == "stale":
        scenario.adopt("replacement", 71)

    job = LocalJobRecord(
        job_id="ci-31",
        kind=LocalJobKind.PR_CI_FAILURE,
        repository=PRODUCT,
        target_number=31,
        upstream_attempt="implementation",
        upstream_incarnation="implementation-attempt",
        backend_name="gemini" if legacy_backend else "codex",
        input_identity="ci-input",
        invocation_input=json.dumps({"invocation_input": json.dumps({"failed_checks": ["unit"]})}),
        state=LocalJobState.RUNNING,
        execution_incarnation="attempt-1",
        runner_owner="runner",
        adopted_specification_id=captured,
    )
    prepared = SimpleNamespace(workspace=scenario.p, authority=SimpleNamespace(head_sha=scenario.product_sha, head_ref="product-17"))
    config = AutomationConfig()
    config.repo_name = PRODUCT
    config.MAX_FIX_ATTEMPTS = 1
    manager = MagicMock(spec=BackendManager)
    executed_backend = "antigravity" if legacy_backend else "codex"
    manager.get_last_execution_identity.return_value = (executed_backend, executed_backend, "fixture")
    manager.run_test_fix_prompt.return_value = "focused"
    initial = MagicMock(return_value="initial")
    singleton = MagicMock(side_effect=AssertionError("legacy singleton"))
    monkeypatch.setattr(pr_processor.GitHubClient, "get_instance", singleton)
    monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", lambda **kwargs: manager)
    backend_config = MagicMock()
    backend_config.resolve_backend_type.return_value = "codex"
    if legacy_backend:
        backend_config.resolve_backend_type.side_effect = ValueError("gemini has no resolvable implementation type")
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **kwargs: backend_config)
    contexts = MagicMock(wraps=pr_processor.get_linked_issues_context)
    monkeypatch.setattr(pr_processor, "get_linked_issues_context", contexts)
    monkeypatch.setattr(pr_processor, "run_llm_prompt", initial)
    monkeypatch.setattr(pr_processor, "get_commit_log", lambda **kwargs: "")
    monkeypatch.setattr(pr_processor, "_get_github_actions_logs", MagicMock(return_value="FAILED test_selected.py::test_case"))
    monkeypatch.setattr(pr_processor, "extract_all_failed_tests", lambda logs: ["test_selected.py"])
    monkeypatch.setattr(pr_processor, "extract_important_errors", lambda result: "AssertionError")
    monkeypatch.setattr(pr_processor, "_submit_ci_repair_candidate", lambda *args: pytest.fail("unexpected publication"))
    monkeypatch.delenv("AUTO_CODER_DEFER_LOCAL_TESTS", raising=False)
    github.get_pull_request = MagicMock(return_value=scenario.github.product_pr)
    github.get_pr_details = MagicMock(return_value={"state": "closed" if fault == "closed" else "open"})
    (scenario.p / "test_selected.py").touch()
    checks = []

    def verify(config, *, test_file, workspace_root):
        checks.append((test_file, workspace_root))
        if fault == "changed_after_edit":
            scenario.adopt("replacement", 71)
        return {"command": "scripts/test.sh", "test_file": test_file, "success": False, "return_code": 1, "output": "AssertionError"}

    monkeypatch.setattr(pr_processor, "run_local_tests", verify)
    assert pr_processor.build_durable_ci_correction(job, prepared, None, config) is None
    if race or fault in {"none", "unmanaged", "changed_after_entry", "changed_after_edit"}:
        result = _run_ci_adapter(job, prepared, scenario, github, config, fault)
    else:
        # Exercise the callback guard itself even for cases rejected earlier by the adapter.
        correction = pr_processor.build_durable_ci_correction(job, prepared, github, config)
        assert correction.request.github_client is github
        with correction.execution_context():
            result = execute_correction_without_publication(correction.request, correction.diagnostics, correction.failed_tests, correction.ports, correction.extract_failed_tests)
    singleton.assert_not_called()
    assert not result.candidate_head
    if race:
        assert initial.call_count == boundary - 1
        manager.run_test_fix_prompt.assert_not_called()
        assert result.attempt_started is (boundary == 2)
        assert len(checks) == contexts.call_count == boundary - 1
        assert [call.args for call in ordinary.call_args_list] == [(github, PRODUCT)] * boundary
        assert scenario.github.api.git.get_blob.call_count == 1
        assert ("failed its size or Git object identity check" if fault.startswith("unavailable_") else "became managed") in result.failure_reason
        return
    if fault == "changed_after_entry":
        assert scenario.github.api.git.get_blob.call_count == 1
        assert github.get_pull_request_metadata_strict.call_count == 4  # builder, entry, exact target, initial
    refusals = {
        "missing": "retained repair does not identify",
        "wrong_scope": "does not match its confirmed role",
        "changed_after_entry": "does not match its confirmed role",
        "corrupt": "failed its size or Git object identity check",
        "stale": "retained repair does not identify",
    }
    if fault in refusals:
        assert refusals[fault] in result.failure_reason and not result.attempt_started
        contexts.assert_not_called()
        initial.assert_not_called()
        manager.run_test_fix_prompt.assert_not_called()
        assert checks == []
        return
    assert result.attempt_started and initial.call_count == 1
    assert initial.call_args.kwargs["backend_manager"] is manager
    if legacy_backend:
        assert "FAILED test_selected.py::test_case" in initial.call_args.args[0]
    if fault == "unmanaged":
        assert result.failure_reason == ""
        assert manager.run_test_fix_prompt.call_count == 1
        for call in initial.call_args_list + manager.run_test_fix_prompt.call_args_list:
            assert "Linked Issue #42: Original child" in call.args[0]
            assert child.body in call.args[0]
            assert "Parent Issue #41 (CONTEXT ONLY - Parent of #42): Original parent" in call.args[0]
            assert "Keep the original parent context." in call.args[0]
        assert [call.args for call in ordinary.call_args_list] == [(github, PRODUCT)] * 2
        assert contexts.call_count == 2
        assert all(call.args[0] is github and call.args[4] is ordinary.return_value for call in contexts.call_args_list)
        assert [call.args for call in github.get_parent_issue_details.call_args_list] == [(PRODUCT, 42)] * 2
        assert [call.args for call in github.get_parent_issue_body.call_args_list] == [(PRODUCT, 42)] * 2
        planning.assert_not_called()
        return
    assert {call.args for call in planning.call_args_list} == {(SPEC,)}
    assert scenario.github.api.git.get_blob.call_count == (1 if fault == "closed" else 2)
    if fault == "none":
        assert github.get_pull_request_metadata_strict.call_count == 5  # builder, entry, exact target, initial, focused
    assert [call.args[0] for call in contexts.call_args_list] == [github] * (2 if fault == "none" else 1)
    github.get_pull_request.assert_called_once_with(PRODUCT, 31)
    assert checks == [("test_selected.py", scenario.p)] * (2 if fault == "none" else 1)
    assert manager.run_test_fix_prompt.call_count == (1 if fault == "none" else 0)
    if fault == "changed_after_edit":
        assert "retained repair does not identify" in result.failure_reason
    else:
        assert result.failure_reason == ""
    for call in initial.call_args_list + manager.run_test_fix_prompt.call_args_list:
        assert DOCUMENT in call.args[0] and "REQ-999" not in call.args[0]
