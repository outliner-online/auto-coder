"""Exact ordinary Issue publication and CI repair with a synthetic broker boundary."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder import local_job_handoff, opensandbox_issue, pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.issue_dispatch import IssueDispatchGuard
from auto_coder.issue_job_finalizer import PrCreationEvidence
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobState
from auto_coder.local_review_repair import LocalReviewRepairStore
from auto_coder.opensandbox_broker import FixtureRequest, LeaseJournal
from auto_coder.opensandbox_broker_transport import BrokerError
from auto_coder.opensandbox_issue import OPENSANDBOX_DURABLE_OUTPUT, OPENSANDBOX_PROVIDER, _Broker
from auto_coder.opensandbox_native_session import Evidence
from auto_coder.opensandbox_session_binding import RepairPublication, SessionPublication
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer
from auto_coder.pr_repair_dispatch import RepairDisposition, RepairKind
from auto_coder.pr_repair_finalizer import PRRepairPublicationDisposition
from tests.test_issue_job_finalizer import _completed_job, _finalizer, git
from tests.test_z_local_ci_repair_job import Harness, metadata, snapshot

pytestmark = pytest.mark.usefixtures("_use_real_commands", "repair_controller_identity")


def test_broker_binding_is_exact_expiring_and_single_use(tmp_path, monkeypatch):
    import auto_coder.opensandbox_broker as broker

    monkeypatch.setattr(broker.time, "time", lambda: 1000)
    journal = LeaseJournal(tmp_path / "broker.sqlite", "scope")
    publication = SessionPublication("owner/repo", 41, "a" * 64, "11111111-1111-4111-8111-111111111111", "b" * 40, 17, "issue-41-attempt-1", "c" * 40)
    request = FixtureRequest(publication.job, publication.incarnation, "fixture", 1, branch=publication.ref)
    journal.reserve_session(request)
    with pytest.raises(BrokerError, match="already reserved"):
        journal.reserve_session(replace(request, job_id="d" * 64))
    with pytest.raises(BrokerError, match="cannot be bound"):
        journal.bind_session(publication)
    lease = journal.bind(journal.claim(request, 180), "sandbox-1")
    journal.complete_session(request, lease, Evidence("sandbox-1", "thread-1", "turn-1"))
    with pytest.raises(BrokerError, match="cannot be bound"):
        journal.bind_session(publication)
    journal.authorize_retention(lease, "fixture-ack")
    journal.retire(lease, "accepted-retained")
    with pytest.raises(BrokerError, match="cannot be bound"):
        journal.bind_session(replace(publication, incarnation="22222222-2222-4222-8222-222222222222"))
    journal.bind_session(publication)
    reopened = LeaseJournal(journal.path, "scope")
    reopened.bind_session(publication)
    with pytest.raises(BrokerError, match="cannot be bound"):
        reopened.bind_session(replace(publication, pr=18))
    with pytest.raises(BrokerError, match="unavailable, expired or consumed"):
        reopened.consume_session(replace(publication, head="d" * 40))
    monkeypatch.setattr(broker.time, "time", lambda: 1000 + 86400)
    with pytest.raises(BrokerError, match="expired"):
        reopened.consume_session(publication)
    monkeypatch.setattr(broker.time, "time", lambda: 1001)
    ready = Barrier(2, timeout=5)

    def claim(ledger):
        ready.wait()
        try:
            return ledger.consume_session(publication)
        except BrokerError as exc:
            assert "consumed" in str(exc)
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(claim, [journal, reopened]))
    assert results.count(Evidence("sandbox-1", "thread-1", "turn-1")) == results.count(None) == 1
    with pytest.raises(BrokerError, match="consumed"):
        journal.consume_session(publication)


def _assert_conflict_refused_after_selector_drift(case, store, published, github, source, remote, monkeypatch):
    from auto_coder.local_job_handoff import LocalJobOffer, LocalJobStore, PRRepairAdmission

    repo = "owner/repo"
    if case == "conflict_removed":
        monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_SESSION_PR")
    else:
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SESSION_PR", "owner/repo#19")
    store = LocalJobStore(store.path)
    head = published["head"]
    (source / "counter.txt").write_text("conflicting base change\n")
    git(source, "add", "counter.txt")
    git(source, "commit", "-m", "Conflicting base")
    git(source, "push", "origin", "main")
    base = git(remote, "rev-parse", "main")
    published["base"]["sha"] = base
    published.update(merged=False, mergeable=False, mergeable_state="dirty")
    github.api_for.return_value.pulls.get.return_value = published
    github.get_branch_tip_sha_strict.return_value = base
    with (
        pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(store, "execution-17")),
        patch.object(pr_processor, "_resolve_cloud_task_origin") as lookup,
        patch.object(pr_processor, "_delegate_cloud_merge_conflict_repair_result") as send,
        patch.object(pr_processor, "_checkout_pr_branch") as checkout,
        patch("auto_coder.local_pr_repair_job.offer_local_pr_repair_job") as offer_job,
    ):
        actions = pr_processor._start_mergeability_remediation(17, "DIRTY", repo, github)
        local = pr_processor._offer_selected_local_pr_repair(repo, published, RepairKind.MERGE_CONFLICT, github, conflict_eligible=True)
        cloud = pr_processor._dispatch_cloud_conflict_repair(repo, published, github, resolved_origin=SimpleNamespace(provider="codex-cloud", task_id="task_e_17", client=github))
        for result in (actions.repair_result, local, cloud):
            assert result is not None and result.disposition is RepairDisposition.DEFERRED
            assert not result.receipt and "OpenSandbox" in result.reason
        for boundary in (lookup, send, checkout, offer_job):
            boundary.assert_not_called()
    assert not store.discover_unsettled()
    with patch("auto_coder.llm_backend_config.get_llm_config") as config:
        config.return_value.resolve_backend_type.return_value = "codex"
        route = pr_processor._select_recovered_review_repair_route(repo, published, github, None, ci=True)
        assert route.disposition is pr_processor.ReviewRepairRouteDisposition.UNAVAILABLE
        assert "exact session selection" in route.reason
        config.assert_not_called()
    assert opensandbox_issue.opensandbox_conflict_blocked(repo, 17)
    assert not opensandbox_issue.opensandbox_conflict_blocked(repo, 18, store)
    empty = LocalJobStore(store.path.parent / "empty.sqlite")
    assert opensandbox_issue.opensandbox_conflict_blocked(repo, 17, empty)
    assert not opensandbox_issue.opensandbox_conflict_blocked(repo, 18, empty)

    kind = LocalJobKind.PR_MERGE_CONFLICT
    offer = LocalJobOffer(kind, repo, 17, "queued", "codex", "{}")
    evidence = PRRepairAdmission(repo, head["ref"], head["sha"], repo, "main", base, "merge_conflict", "evidence", "upstream", pr_open=True, pr_unmerged=True, local_route=True, owner_allowed=True, conflict_eligible=True)
    queued = store.offer_pr_repair(offer, evidence, LocalReviewRepairStore(source.parent / "reviews.sqlite"))
    claim = store.claim(queued.job_id, "runner")
    assert claim.acquired
    editor = MagicMock()
    adapter = build_pr_local_job_adapters(github, AutomationConfig(), store, repository_path=source, conflict_editor_factory=editor)[kind]
    with patch("auto_coder.pr_local_job_runtime.assess_pr_automation") as automation:
        assert not adapter.authorize_provider_entry(claim.record)
        automation.assert_not_called()
    github.get_branch_tip_sha_strict.assert_called_once_with(repo, "main")
    editor.assert_not_called()
    assert not store.get(queued.job_id).provider_entered
    assert git(remote, "rev-parse", head["ref"]) == head["sha"]


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "stale_publication",
        "moved_head",
        "unknown_execution",
        "review",
        "conflict_removed",
        "conflict_changed",
        "ci_export_head",
        "ci_export_base",
        "ci_export_adoption",
        "ci_export_healed",
        "ci_export_generation",
        "review_export_discussion",
        "review_export_adoption",
        "review_export_head",
        "review_export_base",
        "ci_export_selector",
        "review_export_selector",
    ],
)
def test_confirmed_issue_publication_controls_normal_ci_runner_and_repair_publisher(tmp_path, monkeypatch, case):
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts

    for key, value in {
        "AUTO_CODER_OPENSANDBOX_ISSUE": "owner/repo#41",
        "AUTO_CODER_OPENSANDBOX_SESSION_ISSUE": "owner/repo#41",
        "AUTO_CODER_OPENSANDBOX_SESSION_PR": "owner/repo#17",
        "AUTO_CODER_OPENSANDBOX_SOCKET": str(tmp_path / "fixture.sock"),
        "AUTO_CODER_OPENSANDBOX_BROKER_UID": "1001",
        "AUTO_CODER_OPENSANDBOX_IMAGE": "fixture@sha256:" + "e" * 64,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)

    def initial(_store, _job, workspace, _prompt):
        (workspace / "counter.txt").write_text("1\n")
        return OPENSANDBOX_DURABLE_OUTPUT

    branch = "issue-41-attempt-1"
    source, remote, store, slots, initial_job = _completed_job(tmp_path, backend_name=OPENSANDBOX_PROVIDER, work_branch=branch, provider=initial)
    record = store.get(initial_job.job_id)
    assert record is not None
    journal = LeaseJournal(tmp_path / "broker.sqlite", "scope")
    initial_request = FixtureRequest(record.job_id, record.execution_incarnation, "fixture", 1, branch=branch)
    journal.reserve_session(initial_request)
    lease = journal.bind(journal.claim(initial_request, 180), "sandbox-1")
    journal.retain_execd_token(lease, "fixture-capability")
    journal.complete_session(initial_request, lease, Evidence("sandbox-1", "thread-1", "turn-1"))
    journal.authorize_retention(lease, "fixture-ack")
    journal.retire(lease, "accepted-retained")
    published = {}
    creates = []

    def create(*_):
        creates.append(17)
        published.update(metadata(git(remote, "rev-parse", branch), record.source_commit))
        published["head"]["ref"] = branch
        published["body"] += "\nCloses #41"
        return PrCreationEvidence("accepted", pr_number=17)

    finalizer = _finalizer(store, slots, lambda *_: published or None, create)

    def read_publication(*_):
        if case == "stale_publication":
            return {**published, "head": {**published["head"], "sha": "f" * 40}}
        return published

    monkeypatch.setattr(finalizer._github, "get_pull_request_metadata_strict", read_publication, raising=False)
    bindings = []

    def bind(_broker, binding):
        assert creates == [17]
        assert finalizer._binding_store("owner/repo").get_by_pr(17).binding.pr_number == 17
        assert git(remote, "rev-parse", branch) == binding.head
        bindings.append(binding)
        journal.bind_session(binding)

    monkeypatch.setattr(_Broker, "bind_session", bind)
    result = finalizer.finalize(record.job_id)
    if case == "stale_publication":
        assert result.disposition == "pending" and bindings == []
        assert store.get_effect(record.job_id, record.execution_incarnation, "pr").state == "pending"
        assert store.get_effect(record.job_id, record.execution_incarnation, "opensandbox_session").state == "pending"
        assert store.get_effect(record.job_id, record.execution_incarnation, "association") is None
        return
    assert result.disposition == "published", result.diagnostic
    assert len(bindings) == 1

    if case == "moved_head":
        git(source, "fetch", "origin", branch)
        git(source, "switch", "--detach", "FETCH_HEAD")
        git(source, "commit", "--allow-empty", "-m", "advance published head")
        git(source, "push", "origin", f"HEAD:refs/heads/{branch}")
        published["head"]["sha"] = git(remote, "rev-parse", branch)
    head = published["head"]["sha"]

    github = MagicMock()
    github.get_pull_request_metadata_strict.side_effect = lambda *_: {**published, "head": {**published["head"], "sha": git(remote, "rev-parse", branch)}}
    from auto_coder.pr_automation_guard import PRCommitHistory

    github.get_pr_automation_history_strict.side_effect = lambda *_: PRCommitHistory(git(remote, "rev-parse", branch), 0, ())
    github.get_authenticated_user_login.return_value = "controller"
    github.get_authenticated_controller_identity.return_value = None
    managed = SimpleNamespace(adoption=SimpleNamespace(adoption_id=record.adopted_specification_id))
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_pr", lambda *_args, **_kw: managed)
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_repair", lambda *_: managed)
    monkeypatch.setattr(local_job_handoff, "default_local_job_db_path", lambda: store.path)
    monkeypatch.setattr(pr_processor, "WorkflowPrBindingRepository", finalizer._binding_store)
    monkeypatch.setattr(
        IssueDispatchGuard,
        "inspect",
        lambda *_args, **_kw: SimpleNamespace(provider=OPENSANDBOX_PROVIDER, backend_name=record.backend_name, claim_incarnation=record.upstream_incarnation, provider_reference=record.job_id),
    )
    monkeypatch.setattr(pr_processor, "check_pr_repair_exhaustion", lambda *_args, **_kw: None)

    if case.startswith("conflict_"):
        _assert_conflict_refused_after_selector_drift(case, store, published, github, source, remote, monkeypatch)
        return

    exported = []
    original_pack = opensandbox_issue._source_pack

    def export_then_change(*args, **kwargs):
        size = original_pack(*args, **kwargs)
        exported.append(size)
        if case.endswith("_head"):
            github.get_pull_request_metadata_strict.side_effect = lambda *_: {**published, "head": {**published["head"], "sha": "a" * 40}}
        elif case.endswith("_base"):
            published["base"]["sha"] = "a" * 40
        elif case.endswith("_selector"):
            monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_SESSION_PR")
        elif case.endswith("_adoption"):

            def revoked(*_):
                raise RuntimeError("adopted contract revoked")

            monkeypatch.setattr(ManagedImplementationContracts, "resolve_repair", revoked)
        elif case == "review_export_discussion":
            github.get_pr_review_threads_strict.return_value = [replace(discussion, is_resolved=True)]
        return size

    if "_export_" in case:
        monkeypatch.setattr(opensandbox_issue, "_source_pack", export_then_change)
    receipts = []

    def record_receipt(_broker, receipt):
        assert git(remote, "rev-parse", branch) == receipt.resulting_head
        journal.record_repair_publication(receipt)
        LeaseJournal(journal.path, "scope").record_repair_publication(receipt)
        with pytest.raises(BrokerError):
            journal.record_repair_publication(replace(receipt, job="0" * 64))
        with pytest.raises(BrokerError):
            journal.record_repair_publication(replace(receipt, resulting_head="0" * 40))
        receipts.append(receipt)

    def accept_repair(request, binding):
        waiting = journal.claim(replace(initial_request, job_id=request["job_id"], incarnation=request["execution_incarnation"]), 180)
        active, _token = journal.attach_repair(waiting, binding, journal.available_session(binding))
        journal.confirm_reactivation(active)
        prior = journal.consume_session(binding)
        if case != "unknown_execution":
            journal.complete_repair(binding, Evidence(prior.sandbox, prior.thread, "turn-2"), active)
            premature = RepairPublication(binding.repository, binding.pr, binding.ref, request["job_id"], request["execution_incarnation"], binding.head, "f" * 40)
            with pytest.raises(BrokerError, match="accepted repair lease"):
                journal.record_repair_publication(premature)
            journal.authorize_retention(active, "repair-ack")
            journal.retire(active, "accepted-retained")
        return prior

    monkeypatch.setattr(_Broker, "record_repair_publication", record_receipt)

    if case.startswith("review"):
        from auto_coder.invocation_admission import InvocationAdmissionGate
        from auto_coder.local_job_runner import LocalJobRunner
        from auto_coder.pr_correction_job import PRCorrectionJobAdapter, build_captured_executor
        from auto_coder.util.gh_cache import PullRequestRoutingMetadata, ReviewThread, ReviewThreadComment

        managed.render = lambda: "Fixture adopted counter contract"
        discussion = ReviewThread(id="review-thread", comments=[ReviewThreadComment(database_id=101, body="Correct counter.txt to 2.", author_login="reviewer", author_id=52)])
        github.get_pr_review_threads_strict.return_value = [discussion]
        github.get_pull_request_routing_metadata_strict.return_value = PullRequestRoutingMetadata("https://api.github.com", "owner/repo", 17, "open", published["body"], "owner/repo", branch, head, "alice")
        monkeypatch.setattr(pr_processor, "controller_author_set_for_client", lambda *_: "controller")
        monkeypatch.chdir(source)

        review_calls = []

        def review_execute(_self, request, workspace, identity, pack, _seconds):
            review_calls.append(request)
            assert git(workspace, "rev-parse", "HEAD") == head == identity["source_commit"]
            assert pack.read(4) == b"PACK"
            assert accept_repair(request, SessionPublication.parse(request["repair"])).thread == "thread-1"
            (workspace / "counter.txt").write_text("2\n")

        monkeypatch.setattr(_Broker, "execute", review_execute)
        outcome = pr_processor._delegate_cloud_review_thread_repair("owner/repo", published, github_client=github, unresolved_threads=(discussion,), config=AutomationConfig())
        jobs = [job for job in store.discover_unsettled() if job.kind is LocalJobKind.PR_REVIEW_CORRECTION]
        assert len(jobs) == 1, list(outcome)
        adapter = PRCorrectionJobAdapter(github, build_captured_executor, store)
        runner = LocalJobRunner(store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter})
        try:
            assert runner.poll() == 1
        finally:
            runner.close(wait=True)
        if "_export_" in case:
            assert review_calls == []
            assert len(exported) == 1 and exported[0] > 0
            assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-1")
            assert git(remote, "rev-parse", branch) == head and not receipts
            return
        assert git(remote, "rev-parse", f"{branch}^") == head, store.get(jobs[0].job_id)
        assert git(remote, "show", f"{branch}:counter.txt") == "2"
        assert len(receipts) == 1
        return

    authority = CIRepairAuthority(True, "current exact-head CI failure", head, snapshot(head))
    with pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(store, "repair-execution")):
        admitted = pr_processor._offer_selected_local_pr_repair(
            "owner/repo",
            published,
            RepairKind.CI_FAILURE,
            github,
            ci_authority=authority,
            repair_store=LocalReviewRepairStore(tmp_path / "reviews.sqlite"),
            store=store,
            failed_checks=({"name": "fixture-test", "id": 101},),
        )
    assert admitted.receipt, admitted.reason
    broker_calls = []
    broker_entries = []

    def execute(_self, request, workspace, identity, pack, _seconds):
        broker_entries.append(tuple(active))
        assert pack.read(4) == b"PACK"
        assert request["durable_session"] is True and request["source_commit"] == identity["source_commit"] == head
        assert git(workspace, "rev-parse", "HEAD") == head and workspace != source
        binding = SessionPublication.parse(request["repair"])
        assert binding == bindings[0]
        broker_calls.append(accept_repair(request, binding))
        if case == "unknown_execution":
            raise BrokerError("synthetic lost response")
        (workspace / "counter.txt").write_text("2\n")

    monkeypatch.setattr(_Broker, "execute", execute)

    after_export = authority
    if case == "ci_export_healed":
        after_export = CIRepairAuthority(False, "CI recovered", head)
    if case == "ci_export_generation":
        fact = authority.snapshot.facts[0]
        changed = replace(fact, execution=replace(fact.execution, attempt=2))
        after_export = replace(authority, snapshot=replace(authority.snapshot, facts=(changed,)))
        assert after_export.failure_identities != authority.failure_identities

    reads = []
    active = []

    @contextmanager
    def current_ci(*_args, **_kw):
        reads.append(bool(exported))
        active.append(len(reads))
        try:
            yield after_export if exported else authority
        finally:
            active.pop()

    monkeypatch.setattr("auto_coder.ci_repair_authority.current_ci_failure_authority", current_ci)
    monkeypatch.setattr(pr_processor, "build_durable_ci_correction", lambda *_args: pytest.fail("fresh local backend invoked"))
    adapter = build_pr_local_job_adapters(github, AutomationConfig(), store, repository_path=source)[LocalJobKind.PR_CI_FAILURE]
    harness = Harness(tmp_path, source, remote, head, record.source_commit, store, github)
    runner = harness.runner(adapter)
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)
    completed = store.get(admitted.receipt)
    assert completed is not None and completed.backend_name == OPENSANDBOX_PROVIDER
    assert git(remote, "rev-parse", branch) == head
    if case != "success":
        assert completed.invocation_outcome is not InvocationOutcome.COMPLETED
        if "_export_" in case:
            assert len(exported) == 1 and exported[0] > 0
            assert completed.invocation_outcome is InvocationOutcome.FAILED
            assert completed.provider_entered and not broker_entries and not broker_calls and not receipts
            if case in {"ci_export_healed", "ci_export_generation"}:
                assert reads == [False, True]
            assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-1")
        elif case == "moved_head":
            assert broker_calls == [] and not completed.provider_entered
        else:
            assert broker_calls == [Evidence("sandbox-1", "thread-1", "turn-1")]
            with pytest.raises(BrokerError, match="consumed"):
                journal.consume_session(bindings[0])
        return
    assert broker_calls == [Evidence("sandbox-1", "thread-1", "turn-1")]
    assert broker_entries == [(2,)] and not active
    assert completed.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING and completed.invocation_outcome is InvocationOutcome.COMPLETED
    assert Path(completed.workspace_path, "counter.txt").read_text() == "2\n"
    wakes = []
    repair_finalizer = build_pr_repair_finalizer(github, store, lambda *args: wakes.append(args) or True)
    repaired = repair_finalizer.finalize(completed.job_id)
    assert repaired.disposition is PRRepairPublicationDisposition.PUBLISHED, repaired.diagnostic
    assert git(remote, "rev-parse", branch) == repaired.candidate_sha
    assert git(remote, "rev-parse", f"{branch}^") == head
    assert git(remote, "show", f"{branch}:counter.txt") == "2"
    assert wakes == [("owner/repo", 17, repaired.candidate_sha)]
    assert len(receipts) == 1 and receipts[0].resulting_head == repaired.candidate_sha
    assert creates == [17]


def test_review_executor_uses_retained_publication_without_constructing_local_backend(tmp_path, monkeypatch):
    import auto_coder.pr_correction_job as correction
    from auto_coder.local_job_handoff import LocalJobRecord
    from auto_coder.local_review_repair import LocalReviewRepairRequest
    from auto_coder.pr_correction_job import PRCorrectionJobAdapter

    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SESSION_PR", "owner/repo#17")
    request = LocalReviewRepairRequest("owner/repo", 17, "owner/repo", "issue-41-attempt-1", "c" * 40, ("finding",), "retained correction")
    import json
    from dataclasses import asdict

    store = local_job_handoff.LocalJobStore(tmp_path / "jobs.sqlite")
    job = LocalJobRecord("review-job", LocalJobKind.PR_REVIEW_CORRECTION, "owner/repo", 17, request.attempt_id, "incarnation", OPENSANDBOX_PROVIDER, "", json.dumps(asdict(request)), LocalJobState.RUNNING)
    adapter = PRCorrectionJobAdapter(MagicMock(), lambda *_: pytest.fail("fresh local backend"), store)
    monkeypatch.setattr(adapter, "_authority_is_current", lambda *_args, **_kw: True)

    def unbound(*_args, **_kw):
        raise BrokerError("missing publication")

    monkeypatch.setattr(correction, "resolve_session_publication", unbound)
    with pytest.raises(BrokerError, match="missing publication"):
        adapter.authorize_provider_entry(job)
    publication = object()
    monkeypatch.setattr(correction, "resolve_session_publication", lambda *_args, **_kw: publication)
    assert adapter.authorize_provider_entry(job)
    assert job.job_id in adapter._executors
    monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_SESSION_PR")
    assert not adapter.authorize_provider_entry(job)
    assert job.job_id not in adapter._executors


def test_first_native_review_scope_is_current_without_settled_history(tmp_path, monkeypatch):
    from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
    from auto_coder.external_review_feedback import retain_external_review_feedback
    from auto_coder.util.gh_cache import PullRequestRoutingMetadata, ReviewThread, ReviewThreadComment

    repo, number, head, ref = "owner/repo", 17, "a" * 40, "issue-41-attempt-1"
    owner = SimpleNamespace(repository=repo, pr_number=number, head_repository=repo, head_ref=ref, implementation_adoption="adopted", target_branch="main", publication_attempt="job-41")
    route = pr_processor.ReviewRepairRouteDecision(
        pr_processor.ReviewRepairRouteDisposition.LOCAL_REQUIRED,
        "fixture publication",
        PullRequestRoutingMetadata("https://api.github.com", repo, number, "open", "", repo, ref, head),
        backend_name=OPENSANDBOX_PROVIDER,
        source_role=owner,
    )
    root = ReviewThreadComment(database_id=51, body="The counter should return 2.", author_login="reviewer", author_id=9)
    thread = ReviewThread(id="thread-1", comments=[root])
    ledger = CanonicalPRBlockerLedger(tmp_path / "blockers.sqlite")
    monkeypatch.setattr(pr_processor, "CanonicalPRBlockerLedger", lambda: ledger)
    monkeypatch.setattr(pr_processor, "controller_author_set_for_client", lambda *_: "controller")
    github = MagicMock()
    live = metadata(head, "b" * 40)
    live["head"]["ref"] = ref
    github.get_pull_request_metadata_strict.return_value = live
    identities = {pr_processor._review_feedback_identity(f"{repo}#{number}:local:", thread, 0)}
    assert retain_external_review_feedback(ledger, repo, number, thread, root, head)
    scope = pr_processor._opensandbox_review_scope(github, route, [thread], identities, "adopted")
    assert scope.reconciliation_key and scope.contract == "adopted" and scope.discussions[0][0] == thread.id
    for observations in ([], [replace(thread, id="moved-thread")], [replace(thread, is_resolved=True)]):
        assert not pr_processor._opensandbox_review_scope(github, route, observations, identities, "adopted").reconciliation_key
    edited = replace(thread, comments=[replace(root, body="Changed after selection")])
    assert pr_processor._opensandbox_review_scope(github, route, [edited], identities, "adopted") != scope
    assert not pr_processor._opensandbox_review_scope(github, route, [thread], identities, "new-adoption").reconciliation_key
    for changed in ({"number": 18}, {"head": {**live["head"], "sha": "c" * 40}}):
        github.get_pull_request_metadata_strict.return_value = {**live, **changed}
        assert not pr_processor._opensandbox_review_scope(github, route, [thread], identities, "adopted").reconciliation_key
    newer_head = "e" * 40
    github.get_pull_request_metadata_strict.return_value = {**live, "head": {**live["head"], "sha": newer_head}}
    moved = replace(route, evidence=replace(route.evidence, head_sha=newer_head))
    assert not pr_processor._opensandbox_review_scope(github, moved, [thread], identities, "adopted").reconciliation_key
    ledger.initialize_namespace("https://api.github.com", repo, 18)
    github.get_pull_request_metadata_strict.return_value = {**live, "number": 18}
    other = replace(route, evidence=replace(route.evidence, number=18), source_role=SimpleNamespace(**{**vars(owner), "pr_number": 18}))
    other_identities = {pr_processor._review_feedback_identity(f"{repo}#18:local:", thread, 0)}
    assert not pr_processor._opensandbox_review_scope(github, other, [thread], other_identities, "adopted").reconciliation_key
