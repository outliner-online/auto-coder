"""Exercise exact-head cleanup sending and native result reconciliation across independent Git histories."""

import json
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from threading import Event

import httpx
import pytest

from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.merge_operation_state import ConfirmationSource, EffectName, MergeOperationIdentity, MergeOperationStore
from auto_coder.planning_pr_observer import PlanningPrObservation
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.specification_candidate_state import CandidateIdentity, CandidateTicket
from auto_coder.specification_cleanup_merge import CleanupMergeService
from auto_coder.specification_cleanup_publication import CleanupPublisher
from auto_coder.specification_cleanup_state import CleanupStore
from auto_coder.specification_repository import specification_pair_identity
from auto_coder.specification_work_state import SpecificationMergeAttempt, WorkConflict, WorkStateStore
from auto_coder.util.gh_cache import PullRequestMergeRoutes
from auto_coder.util.github_request_outcome import DiagnosticTransport
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_managed_implementation_contract import Scenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_cleanup_publication import CleanupGitHub

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class CleanupScenario(Scenario):
    def __init__(self, path, monkeypatch):
        super().__init__(path)
        self.native_db = path / "native.sqlite"
        self.github = CleanupGitHub(self.s)
        term = self.work.cancel(PRODUCT, 17, "cancel-work", "Owner cancelled the work")
        store = self.store()
        record = store.prepare(PRODUCT, 17)
        self.key = record.cleanup_id
        self.parent = self.commit
        record = store.pin_parent(record, self.parent)
        self.binding = self.publisher().publish(PAIR, term, self.adoption, cleanup_id=self.key, parent_sha=self.parent, authorize=lambda: store.authorize(record))
        store.bind(record, self.binding)
        self.head = git(self.s, "rev-parse", self.binding.head_ref)
        self.seen = PlanningPrObservation(self.binding.binding_id, self.binding.purpose, PRODUCT, SPEC, self.binding.pr_number, self.head, SPEC, self.binding.head_ref, SPEC, "planned", "open", False, (), (), "cleanup-revision")
        self.identity = MergeOperationIdentity("https://api.github.com", SPEC, self.binding.pr_number)
        self.routes = PullRequestMergeRoutes(SPEC, self.binding.pr_number, self.head, (), False, False)
        self.github.api.repos.get = lambda *_: {"full_name": SPEC, "id": PAIR.specification.repository_id, "allow_squash_merge": True}
        self.github.api.repos.get_branch = lambda *_: {"name": "planned", "protected": False}
        self.github.get_pr_reviews_strict = lambda *_args, **_kw: []
        self.github.get_check_runs_for_ref_strict = lambda *_: []
        self.github.get_pr_review_threads_strict = lambda *_: []
        self.github.get_pr_merge_routes_strict = lambda *_: self.routes
        self.github.get_pr_automation_history_strict = lambda *_: PRCommitHistory(self.head, 1, (PRCommit(self.head, git(self.s, "show", "-s", "--format=%B", self.head)),))
        self.github._credential_for = self.credential
        self.sends = []
        self.fault = ""
        self.result = ""
        self.hide = False
        read = self.github.get_pull_request_metadata_strict

        def strict(repo, n):
            if self.hide:
                raise TimeoutError("Cleanup PR readback unavailable")
            return read(repo, n)

        self.github.get_pull_request_metadata_strict = strict
        self.http = httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(self.send)))
        monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: self.http)

    def store(self):
        return CleanupStore(WorkStateStore(self.work.path))

    def publisher(self):
        ledgers = {PRODUCT: self.ledger, SPEC: WorkflowPrBindingRepository(SPEC, self.path / "spec-roles.json")}
        return CleanupPublisher(self.github, self.s, ledger_for=ledgers.__getitem__)

    def service(self):
        return CleanupMergeService(self.store(), self.publisher(), MergeOperationStore(self.native_db))

    @staticmethod
    def credential(repository, permissions):
        assert (repository, permissions) == (SPEC, {"contents": "write"})
        return ControllerCredential("cleanup-sender", "personal", repository=SPEC)

    def integrate(self, *, fault="", update=True):
        parent = git(self.s, "rev-parse", "planned")
        git(self.s, "read-tree", parent)
        if fault != "other-deletion":
            git(self.s, "update-index", "--force-remove", "--", "changes/17.md")
        if fault in {"other-deletion", "extra-deletion"}:
            git(self.s, "update-index", "--force-remove", "--", "README.md")
        tree = git(self.s, "write-tree")
        parents = ["-p", parent]
        if fault == "merge-commit":
            parents.extend(("-p", self.head))
        sha = git(self.s, "commit-tree", tree, *parents, data="Integrated cleanup")
        if update:
            git(self.s, "update-ref", "refs/heads/planned", sha, parent)
        return sha

    def send(self, request):
        data = json.loads(request.content)
        assert request.method == "PUT" and request.url.path == f"/repos/{SPEC}/pulls/{self.binding.pr_number}/merge"
        assert request.headers["Authorization"].endswith("cleanup-sender")
        assert data == {"merge_method": "squash", "sha": self.head}
        claim = self.store().get(self.key).attempt
        native = self.service().operations.get_attempt(self.identity, EffectName.MERGE, claim.generation, claim.attempt_id)
        assert native.attempt_scope == "cancellation_cleanup:" + self.binding.binding_id and native.expected_head_sha == self.head
        self.sends.append(self.head)
        if self.fault == "rejected":
            return httpx.Response(422, json={"message": "The S branch rejected the cleanup"}, request=request)
        if self.fault == "transport":
            raise httpx.ReadError("Native request accepted, integration not yet visible", request=request)
        if self.fault == "previously-removed":
            self.integrate()
        self.result = self.integrate(fault=self.fault, update=self.fault not in {"unreachable", "side-branch"})
        if self.fault == "side-branch":
            # This deletion is reachable only through an unrelated merged side branch.
            tree = git(self.s, "rev-parse", self.result + "^{tree}")
            new_tip = git(self.s, "commit-tree", tree, "-p", self.parent, "-p", self.result, data="Other integration")
            git(self.s, "update-ref", "refs/heads/planned", new_tip)
        self.github.pr.update(state="closed", merged=True, merge_commit_sha=self.result)
        if self.fault == "wrong-native-id":
            self.github.pr["head"]["repo"]["id"] = 100
        if self.fault == "loss":
            self.hide = True
            raise httpx.ReadError("Response lost after native cleanup", request=request)
        return httpx.Response(200, json={"merged": True, "sha": self.parent if self.fault == "receipt" else self.result}, request=request)

    def advance(self):
        return self.service().advance(self.key, self.seen)


def _peer_specification(scenario, *, pair=PAIR, head=None, digest="a" * 64):
    spec = pair.specification
    ledger = WorkflowPrBindingRepository(spec.canonical_name, scenario.path / "spec-roles.json")
    reserved = ledger.reserve(
        target_branch=spec.target_branch,
        head_repository=spec.canonical_name,
        head_ref="peer-specification",
        purpose=WorkflowPrPurpose.SPECIFICATION,
        members=(29,),
        publication_attempt="peer-specification",
        implementation_repository=PRODUCT,
        specification_repository=spec.canonical_name,
        specification_branch=spec.target_branch,
    ).binding
    peer = ledger.confirm(reserved.binding_id, 62, repository=spec.canonical_name, target_branch=spec.target_branch, head_repository=spec.canonical_name, head_ref=reserved.head_ref).binding
    scenario.work.register(peer, pair, {29: 0})
    head = head or scenario.head
    identity = CandidateIdentity(peer.binding_id, specification_pair_identity(pair), spec.canonical_name, 62, head, scenario.product_sha, "review", "delivery", ((29, "Document the peer work", "original-29"),), "inputs")
    ticket = CandidateTicket(identity, 1)
    scenario.work.authorize(peer.binding_id, ticket, {29: digest})
    return peer, ticket, SpecificationMergeAttempt(spec.canonical_name, 62, head, 1, "peer-native-attempt")


@pytest.mark.parametrize("first", ["specification", "cleanup", "other-branch", "renamed-specification", "renamed-cleanup", "reused-name", "legacy-name"])
def test_specification_and_cleanup_exclude_each_others_destination_claim(tmp_path, monkeypatch, first):
    scenario = CleanupScenario(tmp_path, monkeypatch)
    spec = PAIR.specification
    if first == "other-branch":
        spec = replace(spec, target_branch="other-planning")
    elif first.startswith("renamed-"):
        spec = replace(spec, canonical_name="example/renamed-planning")
    elif first in {"reused-name", "legacy-name"}:
        spec = replace(spec, repository_id=99 if first == "reused-name" else None)
    peer, ticket, attempt = _peer_specification(scenario, pair=replace(PAIR, specification=spec))
    work = scenario.work
    if first in {"specification", "other-branch", "renamed-specification", "reused-name", "legacy-name"}:
        work.claim_spec_merge(peer.binding_id, ticket, attempt)
        result = scenario.advance()
        if first in {"specification", "renamed-specification", "legacy-name"}:
            assert result.status == "pending" and "PR #62 has an unsettled merge" in result.reason
            assert scenario.sends == [] and scenario.store().get(scenario.key).attempt is None
        else:
            assert result.status == "merged" and scenario.sends == [scenario.head]
        assert work.possible_spec_merge(peer.binding_id) == attempt
    else:
        scenario.fault = "transport"
        assert scenario.advance().status == "unknown"
        assert scenario.sends == [scenario.head] and scenario.store().get(scenario.key).attempt is not None
        with pytest.raises(WorkConflict, match="PR #61 has an unsettled merge"):
            work.claim_spec_merge(peer.binding_id, ticket, attempt)
        assert work.possible_spec_merge(peer.binding_id) is None


@pytest.mark.parametrize("mode", ["squash", "loss"])
def test_retained_native_cleanup_settlement_allows_later_claims_after_reopen(tmp_path, monkeypatch, mode):
    scenario = CleanupScenario(tmp_path, monkeypatch)
    scenario.fault = mode
    outcome = scenario.advance()
    if mode == "loss":
        assert outcome.status == "unknown" and outcome.record.attempt is not None
        scenario.hide = False
        outcome = scenario.advance()
    assert outcome.status == "merged" and outcome.record.attempt is not None
    historical = outcome.record

    # Reopen the existing schema with its retained progress and native attempt.
    work = WorkStateStore(scenario.work.path, existing=True)
    store = CleanupStore(work)
    assert store.get(scenario.key) == historical
    document = b"## Requirements\nREQ-001: Preserve the peer outcome.\n"
    artifact = scenario.s / "changes/29.md"
    artifact.write_bytes(document)
    git(scenario.s, "read-tree", "planned")
    git(scenario.s, "add", "changes/29.md")
    git(scenario.s, "commit", "-qm", "Integrate the next specification")
    commit = git(scenario.s, "rev-parse", "planned")
    peer, ticket, attempt = _peer_specification(scenario, head=commit, digest=sha256(document).hexdigest())
    work.claim_spec_merge(peer.binding_id, ticket, attempt)
    assert work.possible_spec_merge(peer.binding_id) == attempt
    work.adopt(peer.binding_id, ticket, commit, merge_attempt=attempt)

    work.cancel(PRODUCT, 29, "cancel-peer-work", "Owner cancelled the next work")
    peer_cleanup = store.pin_parent(store.prepare(PRODUCT, 29), commit)
    ledger = WorkflowPrBindingRepository(SPEC, tmp_path / "spec-roles.json")
    reserved = ledger.reserve(
        target_branch="planned",
        head_repository=SPEC,
        head_ref="peer-cleanup",
        purpose=WorkflowPrPurpose.CANCELLATION_CLEANUP,
        members=(29,),
        publication_attempt=peer_cleanup.cleanup_id,
        implementation_repository=PRODUCT,
        specification_repository=SPEC,
        specification_branch="planned",
    ).binding
    binding = ledger.confirm(reserved.binding_id, 63, repository=SPEC, target_branch="planned", head_repository=SPEC, head_ref=reserved.head_ref).binding
    reviewed = store.review_head(store.bind(peer_cleanup, binding), commit)
    next_attempt = SpecificationMergeAttempt(SPEC, 63, commit, 1, "peer-cleanup-native-attempt")
    assert store.claim(reviewed, next_attempt).attempt == next_attempt
    assert store.get(scenario.key) == historical
    with work._transaction() as db:
        native = db.execute("SELECT disposition FROM cleanup_native_attempts WHERE cleanup=?", (scenario.key,)).fetchone()
    assert tuple(native) == ("merged",)


@pytest.mark.parametrize("inconsistency", ["missing-native", "missing-progress-attempt", "orphaned-native", "mismatched-attempt", "mismatched-identity"])
def test_inconsistent_cleanup_attempt_evidence_never_releases_destination(tmp_path, monkeypatch, inconsistency):
    scenario = CleanupScenario(tmp_path, monkeypatch)
    mismatched = inconsistency.startswith("mismatched-")
    scenario.fault = "squash" if mismatched else "transport"
    assert scenario.advance().status == ("merged" if mismatched else "unknown")
    peer, ticket, attempt = _peer_specification(scenario)
    with scenario.work._transaction(write=True) as db:
        if inconsistency == "missing-native":
            db.execute("DELETE FROM cleanup_native_attempts WHERE cleanup=?", (scenario.key,))
        elif inconsistency == "missing-progress-attempt":
            db.execute("UPDATE cleanup_progress SET data=json_remove(data, '$.attempt') WHERE id=?", (scenario.key,))
        elif inconsistency == "orphaned-native":
            db.execute("DELETE FROM cleanup_progress WHERE id=?", (scenario.key,))
        elif inconsistency == "mismatched-identity":
            db.execute("UPDATE cleanup_native_attempts SET identity=json_set(identity, '$[1]', 99) WHERE cleanup=?", (scenario.key,))
        else:
            db.execute("UPDATE cleanup_native_attempts SET attempt=json_set(attempt, '$.head_sha', ?) WHERE cleanup=?", ("b" * 40, scenario.key))
    with pytest.raises(WorkConflict, match="PR #61 has an unsettled merge"):
        scenario.work.claim_spec_merge(peer.binding_id, ticket, attempt)


def test_cleanup_possible_send_survives_controller_process_exit(tmp_path, monkeypatch):
    scenario = CleanupScenario(tmp_path, monkeypatch)
    scenario.fault = "transport"
    peer, ticket, attempt = _peer_specification(scenario)

    def send():
        assert scenario.advance().status == "unknown"
        assert scenario.sends == [scenario.head]

    worker = multiprocessing.get_context("fork").Process(target=send)
    worker.start()
    try:
        worker.join(12)
        assert worker.exitcode == 0
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join(5)
        worker.close()
    reopened = WorkStateStore(scenario.work.path, existing=True)
    assert CleanupStore(reopened).get(scenario.key).attempt is not None
    with pytest.raises(WorkConflict, match="PR #61 has an unsettled merge"):
        reopened.claim_spec_merge(peer.binding_id, ticket, attempt)
    assert reopened.possible_spec_merge(peer.binding_id) is None


@pytest.mark.parametrize("mode", ["squash", "merge-commit", "loss"])
def test_registered_cleanup_requires_exact_integrated_deletion_and_retains_scoped_native_receipt(tmp_path, monkeypatch, mode):
    s = CleanupScenario(tmp_path, monkeypatch)
    s.fault = mode
    # Unrelated target movement is valid on both sides of integration.
    (s.s / "unrelated").write_text("Later planning work")
    git(s.s, "read-tree", "planned")
    git(s.s, "add", "unrelated")
    git(s.s, "commit", "-qm", "Unrelated target advancement")
    outcome = s.advance()
    if mode == "loss":
        assert outcome.status == "unknown" and outcome.record.attempt is not None
        assert s.advance().status == "unknown"
        s.hide = False
        later = git(s.s, "commit-tree", git(s.s, "rev-parse", s.result + "^{tree}"), "-p", s.result, data="Independent later target commit")
        git(s.s, "update-ref", "refs/heads/planned", later)
        outcome = s.advance()
    assert outcome.status == "merged", outcome.reason
    assert outcome.result_sha == s.result and s.result != s.head
    attempt = s.store().get(s.key).attempt
    native = s.service().operations.get_attempt(s.identity, EffectName.MERGE, attempt.generation, attempt.attempt_id)
    assert native.receipt.confirmation_source == (ConfirmationSource.STATE_OBSERVATION if mode == "loss" else ConfirmationSource.OWN_RESPONSE)
    assert native.receipt.merge_commit_sha == s.result
    assert git(s.s, "ls-tree", s.result, "--", "changes/17.md") == ""
    assert git(s.s, "show", s.result + ":unrelated") == "Later planning work"
    assert git(s.p, "rev-parse", "main") == s.product_sha
    assert s.work.work(PRODUCT, 17).terminal.kind == "cancelled"
    assert s.advance().status == "merged" and s.sends == [s.head]


@pytest.mark.parametrize("fault", ["other-deletion", "extra-deletion", "previously-removed", "unreachable", "side-branch", "receipt", "wrong-native-id"])
def test_wrong_integration_can_never_complete_or_repeat_the_possible_cleanup(tmp_path, monkeypatch, fault):
    s = CleanupScenario(tmp_path, monkeypatch)
    s.fault = fault
    result = s.advance()
    assert result.status == "conflict", result.reason
    assert result.record.attempt and not result.record.result_sha
    assert s.advance().status == "conflict"
    assert s.sends == [s.head] and git(s.p, "rev-parse", "main") == s.product_sha


@pytest.mark.parametrize("fault", ["late-closer", "close-route", "queue", "auto", "check", "review", "head-ref", "stale-head", "foreign-role"])
def test_fresh_cleanup_send_checks_refuse_foreign_pr_route_or_feedback_before_transport(tmp_path, monkeypatch, fault):
    s = CleanupScenario(tmp_path, monkeypatch)
    if fault == "late-closer":
        s.github.pr["body"] += "\nFixes example/application#17"
    elif fault == "close-route":
        s.routes = replace(s.routes, closing_issues=((PRODUCT, 17),))
    elif fault == "queue":
        s.routes = replace(s.routes, queued=True)
    elif fault == "auto":
        s.routes = replace(s.routes, auto_merge=True)
    elif fault == "check":
        s.github.get_check_runs_for_ref_strict = lambda *_: [{"head_sha": s.head, "status": "completed", "conclusion": "failure"}]
    elif fault == "review":
        s.github.get_pr_reviews_strict = lambda *_args, **_kw: [{"user": {"login": "operator"}, "state": "CHANGES_REQUESTED", "body": "Hold cleanup"}]
    elif fault == "head-ref":
        s.seen = replace(s.seen, head_ref="external")
    elif fault == "stale-head":
        s.seen = replace(s.seen, head_sha=s.parent)
    else:
        s.seen = replace(s.seen, role="specification")
    result = s.advance()
    assert result.status in {"pending", "conflict"} and result.reason
    assert s.store().get(s.key).attempt is None
    assert not s.sends and git(s.s, "rev-parse", "planned") == s.parent


def test_restart_distinguishes_unclaimed_native_reservation_and_possibly_delivered_cleanup(tmp_path, monkeypatch):
    s = CleanupScenario(tmp_path, monkeypatch)

    class ProcessExit(BaseException):
        pass

    def crash(*args, **kwargs):
        raise ProcessExit()

    with monkeypatch.context() as patch:
        patch.setattr(CleanupStore, "claim", crash)
        with pytest.raises(ProcessExit):
            s.advance()
    assert not s.sends and s.store().get(s.key).attempt is None
    s.service().operations.recover_after_restart()
    s.fault = "transport"
    outcome = s.advance()
    assert outcome.status == "unknown", outcome.reason
    assert outcome.record.attempt and s.sends == [s.head]
    for _ in range(2):
        assert s.advance().status == "unknown"
    assert s.sends == [s.head]


def test_native_definitive_rejection_releases_just_the_exact_claim_without_a_second_send(tmp_path, monkeypatch):
    s = CleanupScenario(tmp_path, monkeypatch)
    s.fault = "rejected"
    outcome = s.advance()
    assert outcome.status == "rejected", outcome.reason
    assert s.store().get(s.key).attempt is None
    assert s.advance().status == "rejected"
    assert s.sends == [s.head]


def test_independent_deletion_of_registered_cleanup_with_no_possible_send_is_already_clean(tmp_path, monkeypatch):
    s = CleanupScenario(tmp_path, monkeypatch)
    sha = s.integrate()
    s.github.pr.update(state="closed", merged=False)
    outcome = s.advance()
    assert outcome.status == "already_clean", outcome.reason
    assert outcome.result_sha == sha and s.store().get(s.key).result_sha == sha
    assert s.sends == [] and s.service().operations.get(s.identity) is None


def test_delayed_sender_cannot_regain_cleanup_native_reservation_after_tombstone(tmp_path, monkeypatch):
    s = CleanupScenario(tmp_path, monkeypatch)
    paused, release = Event(), Event()
    first_attempt = []
    original_claim = CleanupStore.claim

    def delay_first(store, record, attempt):
        if not first_attempt:
            first_attempt.append(attempt)
            paused.set()
            assert release.wait(15)
        return original_claim(store, record, attempt)

    monkeypatch.setattr(CleanupStore, "claim", delay_first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        waiting = pool.submit(s.advance)
        assert paused.wait(15)
        try:
            result = s.advance()
            assert result.status == "merged", result.reason
        finally:
            release.set()
        assert waiting.result().status in {"pending", "conflict"}
    assert s.sends == [s.head]
    retained = s.store().get(s.key)
    assert retained.attempt != first_attempt[0] and retained.status == "merged"
    retired = s.service().operations.get_attempt(s.identity, EffectName.MERGE, first_attempt[0].generation, first_attempt[0].attempt_id)
    assert retired.outcome.removeprefix("stale_") == "confirmed_unsent" and not retired.receipt


def test_closing_directive_added_during_final_ownership_read_blocks_cleanup_wire(tmp_path, monkeypatch):
    s = CleanupScenario(tmp_path, monkeypatch)
    service = s.service()
    original = service.ownership.inspect
    calls = []

    def edit_body(record):
        current = original(record)
        calls.append(current)
        if len(calls) == 2:
            s.github.pr["body"] += "\nCloses example/application#19"
        return current

    monkeypatch.setattr(service.ownership, "inspect", edit_body)
    outcome = service.advance(s.key, s.seen)
    assert outcome.status == "pending" and "closing directive" in outcome.reason
    assert len(calls) == 2 and not s.sends and s.store().get(s.key).attempt is None


def test_crash_after_work_claim_before_transport_cannot_duplicate_the_possible_send(tmp_path, monkeypatch):
    s = CleanupScenario(tmp_path, monkeypatch)
    original = CleanupStore.claim

    class ProcessExit(BaseException):
        pass

    def crash_with_claim(store, record, attempt):
        original(store, record, attempt)
        raise ProcessExit()

    with monkeypatch.context() as patch:
        patch.setattr(CleanupStore, "claim", crash_with_claim)
        with pytest.raises(ProcessExit):
            s.advance()
    s.service().operations.recover_after_restart()
    for _ in range(2):
        result = s.advance()
        assert result.status == "unknown" and result.record.attempt
    assert s.sends == [] and git(s.s, "rev-parse", "planned") == s.parent
