"""Order authenticated no-change outcomes against real product and specification histories."""

import shutil
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_dispatch import CandidateHandoff, DispatchOutcome, IssueAttemptIdentity
from auto_coder.issue_job_finalizer import IssueJobFinalizer
from auto_coder.issue_job_workspace import IssueJobSource, IssueJobWorkspaceProducer
from auto_coder.issue_processor import _apply_issue_actions_directly, _managed_no_change_action
from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.local_job_handoff import LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore
from auto_coder.managed_no_change import ManagedNoChangeService, recover_managed_no_change
from auto_coder.ordinary_issue_adapter import OrdinaryIssueAdapterComposition, OrdinaryIssueAdapterEffects, OrdinaryIssueAdapterInput
from auto_coder.specification_finalization import ProductFinalizationService
from auto_coder.specification_repository import SpecificationPairStore, specification_pair_identity
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_product_verification import ProductScenario

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class Scenario(ProductScenario):
    def __init__(self, path, monkeypatch):
        super().__init__(path)
        self.contract = self.contracts().current(PRODUCT, 17)
        self.direct_incarnation = self.claim("attempt-17")
        self.contracts().resolve_attempt(PRODUCT, 17, "attempt-17", incarnation=self.direct_incarnation)
        monkeypatch.setattr("auto_coder.managed_implementation_contract.ManagedImplementationContracts", lambda *_args, **_kw: self.contracts())
        monkeypatch.setattr("auto_coder.managed_no_change.product_verifier", lambda *_: self.verifier())
        monkeypatch.setattr("auto_coder.specification_product_verification.reviewer_policy", lambda: ("ordinary", False))
        self.responses = [self.evidence()]

    def service(self):
        return ManagedNoChangeService(self.verifier())

    def begin(self):
        return self.service().begin(PRODUCT, 17, self.adoption.adoption_id, specification_pair_identity(PAIR), self.target, ("direct", "attempt-17", self.direct_incarnation))

    def accept_job(self, monkeypatch):
        attempt = "job-attempt"
        self.jobs = LocalJobStore(self.path / "jobs.sqlite")
        identity = IssueAttemptIdentity(*PRODUCT.split("/"), 17, attempt)
        seen = self.dispatch.reserve(identity, CandidateHandoff("codex", "local"))
        assert seen.admitted
        self.contracts().resolve_attempt(PRODUCT, 17, attempt, incarnation=seen.claim_incarnation)
        SpecificationPairStore().bind(17, attempt, PAIR)
        offer = LocalJobOffer(
            LocalJobKind.ISSUE_IMPLEMENTATION,
            PRODUCT,
            17,
            attempt,
            "codex",
            "Implement the adopted contract",
            specification_repository=SPEC,
            specification_branch="planned",
            implementation_target_branch="main",
            specification_pair_identity=specification_pair_identity(PAIR),
            adopted_specification_id=self.adoption.adoption_id,
        )
        assert self.jobs.offer_issue(offer, identity, self.dispatch)
        acquired = self.jobs.claim(offer.job_id)
        self.slots = ImplementationSlotRepository(PRODUCT, 1, self.path / "slots.json", self.path / "retired.json")
        assert self.slots.reserve_new(ImplementationOwner("issue", 17))
        remote, source = self.path / "remote.git", self.path / "controller-checkout"
        subprocess.run(["git", "clone", "--bare", str(self.p), str(remote)], capture_output=True, check=True)
        subprocess.run(["git", "clone", str(remote), str(source)], capture_output=True, check=True)
        self.job = IssueJobWorkspaceProducer(self.jobs, self.path / "workspaces", self.slots).execute(acquired, IssueJobSource(PRODUCT, source, "main", "issue-17"), lambda *_: "ACTION_SUMMARY: Already satisfied")
        monkeypatch.setattr("auto_coder.managed_implementation_contract.ManagedImplementationContracts", lambda *_args, **_kw: self.contracts())

    def finalizer(self):
        def no_pr(*_):
            pytest.fail("No-change delivery must not create or locate a synthetic PR")

        return IssueJobFinalizer(LocalJobStore(self.jobs.path), self.slots, no_pr, no_pr, github=self.github)


def test_managed_job_records_ordered_delivery_and_finishes_after_workspace_disposal(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    s.accept_job(monkeypatch)
    original = LocalJobStore.record_effect

    def fail_first_tail(store, claim, name, state, evidence=""):
        if name == "publication":
            return False
        return original(store, claim, name, state, evidence)

    with monkeypatch.context() as patch:
        patch.setattr(LocalJobStore, "record_effect", fail_first_tail)
        result = s.finalizer().finalize(s.job.job_id)
    work = s.work.work(PRODUCT, 17)
    assert work.terminal and work.terminal.target.kind == "no_change", result.diagnostic
    assert result.disposition == "pending" and s.jobs.get(s.job.job_id).state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING
    shutil.rmtree(s.job.workspace)
    (replay,) = s.finalizer().resume_all(PRODUCT)
    assert replay.disposition == "no_change" and replay.verification_id == work.terminal.target.verification_id
    assert s.jobs.get(s.job.job_id).state is LocalJobState.SETTLED
    assert s.work.work(PRODUCT, 17).terminal == work.terminal and s.finalizer().resume_all(PRODUCT) == ()
    assert s.responses == []


@pytest.mark.parametrize("fault", ["changed", "unavailable"])
def test_recovery_retires_previous_proof_and_requires_fresh_review_of_actual_branch(tmp_path, monkeypatch, fault):
    s = Scenario(tmp_path, monkeypatch)
    row = s.begin()
    real_check = ProductFinalizationService._target_commit
    moved = ""

    def change_or_fail(service, target, adoption):
        nonlocal moved
        if fault == "unavailable":
            raise OSError("Target unavailable")
        git(s.p, "commit", "--allow-empty", "-qm", "Product branch advanced")
        moved = git(s.p, "rev-parse", "main")
        return real_check(service, target, adoption)

    with monkeypatch.context() as patch:
        patch.setattr(ProductFinalizationService, "_target_commit", change_or_fail)
        (outcome,) = recover_managed_no_change(s.github, PRODUCT)
    assert outcome.status == "pending" and s.work.work(PRODUCT, 17).terminal is None and s.service().get(row.id).verification == ""
    with s.work._transaction() as db:
        old = db.execute("SELECT verification FROM retired_verifications").fetchone()[0]
    s.responses = [s.evidence()]
    (accepted,) = recover_managed_no_change(s.github, PRODUCT)
    assert accepted.status == "delivered" and accepted.verification_id != old
    assert accepted.result_sha == (moved or s.target)
    assert s.work.work(PRODUCT, 17).terminal.target.pr_number is None
    assert recover_managed_no_change(s.github, PRODUCT) == ()


def test_sync_no_change_recovers_exact_pass_without_provider_reentry_after_reservation(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)

    class Stopped(BaseException):
        pass

    with monkeypatch.context() as patch:
        patch.setattr(ProductFinalizationService, "reconcile", lambda *_: (_ for _ in ()).throw(Stopped()))
        with pytest.raises(Stopped):
            _managed_no_change_action(s.github, s.contract, "attempt-17", s.direct_incarnation, source=s.target)
    row = s.begin()
    held = s.work.final(row.request)
    assert held and held.state == "reserved" and s.work.work(PRODUCT, 17).terminal is None
    actions = _apply_issue_actions_directly(PRODUCT, {"number": 17}, AutomationConfig(), s.github, implementation_attempt="attempt-17", implementation_incarnation=s.direct_incarnation, managed_contract=s.contract)
    assert any("Recorded verified no-change product delivery" in action for action in actions)
    assert s.work.work(PRODUCT, 17).terminal.result_sha == s.target
    assert s.responses == []


def test_failed_requirements_and_ordered_cancellation_never_promote_no_change_result(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    row = s.begin()
    s.responses = [{"requirements": []}]
    first = s.service().advance(row.id)
    assert first.status == "pending" and s.work.work(PRODUCT, 17).terminal is None
    original = s.work.cancel(PRODUCT, 17, "owner-disposition", "Owner cancelled the work")
    s.responses = []
    assert s.service().advance(row.id).status == "superseded"
    assert s.work.work(PRODUCT, 17).terminal == original and s.service().pending(PRODUCT) == ()


@pytest.mark.parametrize("settled", [True, False])
def test_preexisting_authenticated_managed_job_recovers_without_an_active_slot_or_workspace(tmp_path, monkeypatch, settled):
    s = Scenario(tmp_path, monkeypatch)
    s.accept_job(monkeypatch)
    # Materialize the previous production checkpoints, before ordered delivery was integrated.
    historical = s.verifier().verify_no_change(s.contract, expected_commit=s.job.source_commit)
    assert historical.status == "pass"
    claim = s.finalizer()._claim(s.jobs.get(s.job.job_id))
    assert s.jobs.mark_downstream_pending(claim, executor_token=claim.record.runner_owner)
    assert s.jobs.record_effect(claim, "product_verification", "completed", historical.verification_id)
    if settled:
        for name in ("commit", "publication"):
            assert s.jobs.record_effect(claim, name, "skipped", "No changes")
        assert s.jobs.settle(claim, "no_change")
    shutil.rmtree(s.job.workspace)
    assert s.work.work(PRODUCT, 17).terminal is None
    (outcome,) = s.finalizer().resume_all(PRODUCT)
    assert outcome.disposition == "no_change", outcome.diagnostic
    assert outcome.verification_id == historical.verification_id and s.responses == []
    assert s.work.work(PRODUCT, 17).terminal.target.verification_id == historical.verification_id
    assert s.finalizer().resume_all(PRODUCT) == ()


def test_unknown_historical_verifier_id_never_creates_no_change_authority(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    s.accept_job(monkeypatch)
    claim = s.finalizer()._claim(s.jobs.get(s.job.job_id))
    assert s.jobs.mark_downstream_pending(claim, executor_token=claim.record.runner_owner)
    for name in ("commit", "publication"):
        assert s.jobs.record_effect(claim, name, "skipped", "No changes")
    assert s.jobs.record_effect(claim, "product_verification", "completed", "unattributed-receipt")
    assert s.jobs.settle(claim, "no_change")
    (outcome,) = s.finalizer().resume_all(PRODUCT)
    assert outcome.disposition == "pending" and s.work.work(PRODUCT, 17).terminal is None
    assert s.service().pending(PRODUCT) == () and s.responses == [s.evidence()]


def test_durable_verification_before_reservation_resumes_without_another_model_call(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    row = s.begin()

    class Stopped(BaseException):
        pass

    with monkeypatch.context() as patch:
        patch.setattr(ProductFinalizationService, "reserve", lambda *_: (_ for _ in ()).throw(Stopped()))
        with pytest.raises(Stopped):
            s.service().advance(row.id)
    before = s.service().get(row.id)
    assert before.verification and s.work.final(before.request) is None
    (result,) = recover_managed_no_change(s.github, PRODUCT)
    assert result.status == "delivered" and result.verification_id == before.verification and s.responses == []


def test_formal_amendment_holds_no_change_and_replacement_supersedes_its_original_intent(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    old = s.begin()
    ledger = WorkflowPrBindingRepository(SPEC, s.path / "spec-roles.json")
    binding = ledger.reserve(target_branch="planned", head_repository=SPEC, head_ref="amend", purpose=WorkflowPrPurpose.SPECIFICATION, members=(17,), publication_attempt="amend", implementation_repository=PRODUCT, specification_repository=SPEC, specification_branch="planned").binding
    work = s.work.work(PRODUCT, 17)
    s.work.register(binding, PAIR, {17: work.generation})
    result = s.service().advance(old.id)
    assert result.status == "pending" and s.responses == [s.evidence()]
    assert s.work.work(PRODUCT, 17).terminal is None
    s.work.withdraw(binding.binding_id, "Owner replaced the draft")
    ledger.retire(binding.binding_id)
    s.artifact("## Requirements\nREQ-001: Retain a separately observed behavior.\n")
    s.adopt("replacement", 71)
    assert s.service().advance(old.id).status == "superseded"
    assert s.work.work(PRODUCT, 17).terminal is None and s.responses == [s.evidence()]


def test_direct_worker_authenticates_no_diff_against_product_branch_and_delivers_without_pr(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    monkeypatch.chdir(s.p)
    # The local product mirror substitutes only for the native Git fetch.
    remote = tmp_path / "product.git"
    subprocess.run(["git", "clone", "--bare", str(s.p), str(remote)], check=True, capture_output=True)
    calls = []

    def command(args):
        if args == ["git", "fetch", "origin", "main"]:
            args = ["git", "fetch", str(remote), "main"]
        cp = subprocess.run(args, cwd=s.p, capture_output=True, text=True)
        return SimpleNamespace(success=cp.returncode == 0, stdout=cp.stdout, stderr=cp.stderr, returncode=cp.returncode)

    def provider(prompt):
        assert s.contract.artifact.text in prompt
        calls.append(prompt)
        return "ACTION_SUMMARY: Product already satisfies the contract"

    monkeypatch.setattr("auto_coder.issue_processor.cmd.run_command", command)
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_: 1)
    monkeypatch.setattr("auto_coder.issue_processor.get_commit_log", lambda **_: "")
    monkeypatch.setattr("auto_coder.issue_processor.LabelManager", lambda *_, **_kw: nullcontext(True))
    monkeypatch.setattr("auto_coder.issue_processor.BranchManager", lambda *_, **_kw: nullcontext())
    monkeypatch.setattr("auto_coder.issue_processor.commit_and_push_changes", lambda *_, **_kw: "No changes to commit")
    monkeypatch.setattr(s.github, "get_parent_issue_details", lambda *_: None, raising=False)
    monkeypatch.setattr(s.github, "get_all_sub_issues", lambda *_: [], raising=False)
    git(s.p, "branch", "issue-17_attempt-1", s.target)
    actions = _apply_issue_actions_directly(
        PRODUCT, {"number": 17, "title": "Retain input"}, AutomationConfig(), s.github, backend_manager=SimpleNamespace(_run_llm_cli=provider), specification_pair=PAIR, managed_contract=s.contract, implementation_attempt="attempt-17", implementation_incarnation=s.direct_incarnation
    )
    assert any("Recorded verified no-change product delivery" in a for a in actions), actions
    assert len(calls) == 1 and s.work.work(PRODUCT, 17).terminal.result_sha == s.target


def test_workspace_less_pr_repair_with_equal_issue_number_cannot_consume_no_change(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    s.accept_job(monkeypatch)
    proof = s.verifier().verify_no_change(s.contract, expected_commit=s.job.source_commit)
    claim = s.finalizer()._claim(s.jobs.get(s.job.job_id))
    assert s.jobs.mark_downstream_pending(claim, executor_token=claim.record.runner_owner)
    for name in ("commit", "publication"):
        assert s.jobs.record_effect(claim, name, "skipped", "No changes")
    assert s.jobs.record_effect(claim, "product_verification", "completed", proof.verification_id)
    assert s.jobs.settle(claim, "no_change")
    # Even populated verification checkpoints do not convert a repair into an Issue job.
    with s.jobs._connect() as db:
        db.execute("UPDATE local_jobs SET kind=?,workspace_path='' WHERE job_id=?", (LocalJobKind.PR_CI_FAILURE.value, s.job.job_id))
    result = s.finalizer().finalize(s.job.job_id)
    assert result.disposition == "rejected" and s.service().pending(PRODUCT) == ()
    assert s.work.work(PRODUCT, 17).terminal is None


def test_synchronous_ordinary_adapter_hands_its_reserved_incarnation_to_no_change(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    config = LLMBackendConfiguration.load_from_dict({"backend": {"order": ["codex"]}, "backends": {"codex": {"backend_type": "codex"}}})
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_: config)
    monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", lambda **_: object())
    monkeypatch.setattr("auto_coder.managed_implementation_contract.ManagedImplementationContracts", lambda *_args, **_kw: s.contracts())
    identity = IssueAttemptIdentity(*PRODUCT.split("/"), 17, "sync-adapter")
    captured = []

    def consume(_repo, _issue, _config, github, **kwargs):
        claim = s.dispatch.inspect(identity)
        assert kwargs["managed_contract"] == s.contract
        assert claim.claim_incarnation and kwargs["implementation_attempt"] == identity.implementation_attempt_id
        captured.append(kwargs.get("implementation_incarnation"))
        message = _managed_no_change_action(github, kwargs["managed_contract"], kwargs["implementation_attempt"], kwargs.get("implementation_incarnation", ""), source=s.target)
        return [message]

    effects = OrdinaryIssueAdapterEffects(lambda *_a, **_k: pytest.fail("unexpected cloud provider"), lambda *_a, **_k: pytest.fail("unexpected cloud provider"), consume, lambda *_a, **_k: None)
    request = OrdinaryIssueAdapterInput(PRODUCT, {"number": 17}, AutomationConfig(), s.github, ["codex"], identity, 1, effects, specification_pair=PAIR)
    result = OrdinaryIssueAdapterComposition(s.dispatch).dispatch(request)
    assert captured == [s.dispatch.inspect(identity).claim_incarnation]
    assert result.result.outcome is DispatchOutcome.LOCAL_COMPLETED and "Recorded verified no-change" in result.actions[0]
    assert s.work.work(PRODUCT, 17).terminal.result_sha == s.target


def test_stale_jules_replacement_uses_its_owned_execution_for_the_exact_direct_handoff(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    owner = ImplementationOwner("issue", 17)
    slots = ImplementationSlotRepository(PRODUCT, 1, tmp_path / "slots.json", tmp_path / "retired.json")
    assert slots.reserve_new(owner)
    execution = slots.start_execution(owner, generation="current")
    assert execution
    engine = AutomationEngine(s.github)
    monkeypatch.setattr(engine, "_get_implementation_slots", lambda _repo: slots)
    monkeypatch.setattr(engine, "_get_authoritative_parent_number", lambda *_: None)
    monkeypatch.setattr(engine, "_compute_implementation_generation", lambda *_: "current")
    monkeypatch.setattr("auto_coder.managed_implementation_contract.ManagedImplementationContracts", lambda *_args, **_kw: s.contracts())
    monkeypatch.setattr("auto_coder.automation_engine.IssueImplementationService.execute", lambda _self, _request, ports: ports.dispatch(None))
    monkeypatch.setattr("auto_coder.issue_processor.increment_attempt", lambda *_: 2)
    monkeypatch.setattr("auto_coder.cli_helpers.create_high_score_backend_manager", lambda: object())
    captured = []

    def consume(_repo, _issue, _config, github, **kwargs):
        assert kwargs["managed_contract"] == s.contract and kwargs["implementation_attempt"] == execution
        captured.append(kwargs.get("implementation_incarnation"))
        return [_managed_no_change_action(github, kwargs["managed_contract"], kwargs["implementation_attempt"], kwargs.get("implementation_incarnation", ""), source=s.target)]

    monkeypatch.setattr("auto_coder.issue_processor._take_issue_actions", consume)
    seen = {"number": 17, "state": "open"}
    result = engine._dispatch_stale_jules_replacement(PRODUCT, 17, seen.copy(), seen, "previous")
    assert captured == [execution]
    assert any("Recorded verified no-change" in item for item in result.actions)
    assert s.work.work(PRODUCT, 17).terminal.result_sha == s.target
