"""Offline production replay for the retained OpenSandbox conflict route."""

import hashlib
import json
import struct
from contextlib import nullcontext
from io import BytesIO
from unittest.mock import MagicMock

import pytest

from auto_coder import opensandbox_issue, pr_processor, pr_repair_finalizer
from auto_coder.automation_config import AutomationConfig
from auto_coder.issue_job_finalizer import PrCreationEvidence
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobState
from auto_coder.opensandbox_broker import FixtureRequest, LeaseJournal
from auto_coder.opensandbox_broker_transport import BrokerError
from auto_coder.opensandbox_issue import OPENSANDBOX_DURABLE_OUTPUT, OPENSANDBOX_PROVIDER, OpenSandboxResult, _Broker
from auto_coder.opensandbox_native_session import Evidence
from auto_coder.opensandbox_session_binding import RepairSource
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer
from auto_coder.pr_repair_dispatch import RepairDisposition
from auto_coder.pr_repair_finalizer import PRRepairPublicationDisposition
from tests.test_issue_job_finalizer import _completed_job, _finalizer, git
from tests.test_opensandbox_broker import _created, resource_profile
from tests.test_z_local_ci_repair_job import metadata

pytestmark = pytest.mark.usefixtures("_use_real_commands", "repair_controller_identity")


@pytest.mark.parametrize("case", ["conflict", "base_moves_during_export", "base_moves_after_push", "base_moves_after_failed_push", "head_moves_before_finalize", "clean_merge"])
def test_ordinary_pr_conflict_resumes_retained_owner_against_live_base(tmp_path, monkeypatch, case):
    from auto_coder import development_pr_admission as fence
    from auto_coder.execution_trace import EventKind, Outcome, get_trace_collector
    from auto_coder.invocation_admission import InvocationAdmissionGate
    from auto_coder.local_job_runner import LocalJobRunner
    from auto_coder.opensandbox_broker import Settings
    from auto_coder.opensandbox_broker_payload import _prepare, verify_successor
    from auto_coder.pr_automation_guard import PRCommitHistory
    from tests.test_issue_job_finalizer import admitted_job

    repo, number, issue, branch = "owner/repo", 17, 41, "issue-41-attempt-1"
    conflict_resolved = case in {"conflict", "base_moves_after_push", "base_moves_after_failed_push", "head_moves_before_finalize"}
    image = "fixture@sha256:" + "e" * 64
    for key, value in {
        "AUTO_CODER_OPENSANDBOX_ISSUE": f"{repo}#{issue}",
        "AUTO_CODER_OPENSANDBOX_SESSION_ISSUE": f"{repo}#{issue}",
        "AUTO_CODER_OPENSANDBOX_SESSION_PR": f"{repo}#{number}",
        "AUTO_CODER_OPENSANDBOX_SOCKET": str(tmp_path / "fixture.sock"),
        "AUTO_CODER_OPENSANDBOX_BROKER_UID": "1001",
        "AUTO_CODER_OPENSANDBOX_IMAGE": image,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    monkeypatch.setattr(fence, "REPOSITORY", repo)

    def initial(_store, _job, workspace, _prompt):
        (workspace / "counter.txt").write_text("implementation\n")
        return OPENSANDBOX_DURABLE_OUTPUT

    source, remote, store, slots, initial_job = _completed_job(tmp_path, backend_name=OPENSANDBOX_PROVIDER, work_branch=branch, provider=initial, default_stores=True)
    original = store.get(initial_job.job_id)
    old_base = original.source_commit
    resources = resource_profile(tmp_path, monkeypatch)
    journal = LeaseJournal(tmp_path / "broker.sqlite", "scope", resources)
    first = FixtureRequest(original.job_id, original.execution_incarnation, "fixture", 1, branch=branch)
    lease = _created(journal, first, resources, "sandbox-1")
    journal.retain_execd_token(lease, "fixture-capability")
    original_turn = Evidence("sandbox-1", "thread-1", "turn-1")
    journal.complete_session(first, lease, original_turn)
    journal.authorize_retention(lease, "fixture-ack")
    journal.retire_paused(lease, resources, expected="retain-authorized")

    bindings = []
    receipts = []
    clean_receipts = []

    def bind(_broker, publication):
        journal.bind_session(publication)
        bindings.append(publication)

    def receive_receipt(_broker, receipt):
        journal.record_repair_publication(receipt)
        receipts.append(receipt)

    def receive_clean_receipt(_broker, receipt):
        assert git(remote, "rev-parse", branch) == receipt.resulting_head
        journal.record_clean_merge_publication(receipt)
        clean_receipts.append(receipt)
        if len(clean_receipts) == 1:
            raise opensandbox_issue.OpenSandboxIssueError("Simulated lost clean merge acknowledgement")

    monkeypatch.setattr(_Broker, "bind_session", bind)
    monkeypatch.setattr(_Broker, "record_repair_publication", receive_receipt)
    monkeypatch.setattr(_Broker, "record_clean_merge_publication", receive_clean_receipt)
    published = {}

    def create(*_args):
        published.update(metadata(git(remote, "rev-parse", branch), old_base))
        published["head"]["ref"] = branch
        published["base"]["repo"]["id"] = 1
        published["body"] += f"\nCloses #{issue}"
        return PrCreationEvidence("accepted", pr_number=number)

    finalizer = _finalizer(store, slots, lambda *_: published or None, create)
    monkeypatch.setattr(finalizer._github, "get_pull_request_metadata_strict", lambda *_: published, raising=False)
    created = finalizer.finalize(original.job_id)
    assert created.disposition == "published", created.diagnostic
    (publication,) = bindings
    head = publication.head

    if case != "clean_merge":
        (source / "counter.txt").write_text("advanced base\n")
    (source / "base-only.txt").write_text("preserve the live base change\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "Advance main")
    git(source, "push", "origin", "main")
    live_base = git(remote, "rev-parse", "main")
    assert live_base != old_base
    published.update(title="Conflict replay", labels=[], draft=False, changed_files=1, mergeable=False, mergeStateStatus="DIRTY")
    admission = fence.DevelopmentPRAdmission(number, head)

    def current(repository, pr_number):
        observed = {**published, "html_url": admission.url, "head": {**published["head"], "sha": git(remote, "rev-parse", branch)}}
        fence.require_admitted_pr_read(repository, pr_number, observed)
        return observed

    rest = MagicMock()
    rest.api_for.return_value.pulls.get.side_effect = lambda *_args, **_kw: current(repo, number)
    rest.get_pull_request_metadata_strict.side_effect = current
    rest.get_branch_tip_sha_strict.side_effect = lambda repository, ref: git(remote, "rev-parse", f"refs/heads/{ref}") if repository == repo and ref == "main" else pytest.fail("unrelated ref read")
    rest.get_pr_automation_history_strict.side_effect = lambda *_: PRCommitHistory(git(remote, "rev-parse", branch), 0, ())
    rest.get_authenticated_controller_identity.return_value = None
    rest.get_authenticated_user_login.return_value = "controller"
    rest.get_pr_labels.return_value = []
    github = admitted_job(repo, issue, delegate=rest).github
    cfg = AutomationConfig(repo_name=repo, pr_review_thread_gate=False)
    cfg.AUTO_MERGE = False
    read_pack = opensandbox_issue._source_pack
    broker_calls = []

    if case == "base_moves_during_export":

        def advance_after_export(*args, **kwargs):
            size = read_pack(*args, **kwargs)
            git(source, "commit", "--allow-empty", "-m", "Advance during export")
            git(source, "push", "origin", "main")
            return size

        monkeypatch.setattr(opensandbox_issue, "_source_pack", advance_after_export)

    def execute(_broker, request, workspace, _identity, pack, _seconds, *, on_started):
        assert conflict_resolved
        assert request["protocol"] == 6 and on_started is None
        settings = Settings(tmp_path / "fixture.sock", 1001, 1001, tmp_path, "", tmp_path / "unused", image, repo, issue, old_base, tmp_path / "codex", tmp_path, "fixture", "issue-case", 40000, 60000, 7200, resources, retain_codex_session=True)
        parsed = FixtureRequest.parse(request, settings)
        assert parsed.repair == RepairSource(publication, head)
        assert f"merge main branch into PR #{number}" in parsed.prompt
        assert "counter.txt" in parsed.prompt and "REQ-001" in parsed.prompt
        assert git(workspace, "rev-parse", "MERGE_HEAD") == live_base
        assert parsed.merge_tree == git(workspace, "write-tree")
        executor = tmp_path / "synthetic-executor"
        executor.mkdir()
        (executor / "source.pack").write_bytes(pack.read())
        _prepare(executor, head, frozenset(), merge_tree=parsed.merge_tree)
        assert git(executor / "checkout", "rev-parse", "HEAD") == head
        contents = (executor / "checkout/counter.txt").read_text()
        assert "<<<<<<< HEAD\nimplementation\n=======\nadvanced base\n>>>>>>>" in contents
        assert (executor / "checkout/base-only.txt").read_text() == "preserve the live base change\n"
        waiting = journal.claim(parsed, 180)
        active, _token = journal.attach_repair(waiting, publication, journal.available_session(publication), resources)
        journal.begin_resume(active, resources)
        journal.confirm_reactivation(active)
        prior = journal.consume_session(publication, active)
        broker_calls.append(prior)
        journal.complete_repair(publication, Evidence(prior.sandbox, prior.thread, "turn-2"), active)
        journal.authorize_retention(active, "repair-ack")
        journal.retire_paused(active, resources, expected="retain-authorized")
        resolved = b"implementation and advanced base\n"
        header = json.dumps(dict(path="counter.txt", size=len(resolved), digest=hashlib.sha256(resolved).hexdigest(), executable=False)).encode()
        changes = BytesIO(struct.pack("!I", len(header)) + header + resolved + b"\0" * 4)
        opensandbox_issue._import_changes(workspace, changes.read, lambda: None)
        return OpenSandboxResult("ACTION_SUMMARY: Resolved the retained merge conflict", durable_session=True)

    monkeypatch.setattr(_Broker, "execute", execute)
    collector = get_trace_collector()
    with fence.development_pr_scope(admission), collector.start_execution(repo, "pr", number, origin="explicit-single-target"):
        result = pr_processor.process_pull_request(github, cfg, repo, current(repo, number), local_repair_context=pr_processor.LocalPRRepairContext(store, "execution-17"))
    assert result.repair_result is not None, (result.actions_taken, result.error)
    assert result.repair_result.disposition is RepairDisposition.DEFERRED
    assert result.repair_result.local_handoff is not None, result.repair_result.reason
    job_id = result.repair_result.receipt
    events = collector.get_snapshot(repository=repo, item_type="pr", item_number=number).events
    (delegation,) = [event for event in events if event.stage_id == "pr.repair-delegation" and event.facts and event.facts.get("job_id") == job_id]
    assert delegation.facts["backend"] == OPENSANDBOX_PROVIDER
    assert delegation.facts["repair_kind"] == "merge_conflict"
    assert delegation.facts["admission_status"] == "admitted"
    claim = store.get_pr_repair_claim(job_id)
    assert (claim.head_sha, claim.base_identity) == (head, live_base)
    assert [job.kind for job in store.discover_unsettled()] == [LocalJobKind.PR_MERGE_CONFLICT]
    adapters = build_pr_local_job_adapters(github, cfg, store, repository_path=source, conflict_editor_factory=lambda *_: pytest.fail("replacement editor invoked"))
    runner = LocalJobRunner(store, InvocationAdmissionGate(), repository=repo, capacity=1, adapters=adapters)
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)

    completed = store.get(job_id)
    assert completed.backend_name == OPENSANDBOX_PROVIDER
    events = collector.get_snapshot(repository=repo, item_type="pr", item_number=number).events
    continuations = [event for event in events if event.stage_id == "llm.local-execution" and event.kind == EventKind.STAGE_RESULT.value and event.facts and event.facts.get("invocation_id") == completed.execution_incarnation]
    if case == "clean_merge":
        assert continuations == []
    else:
        (continuation,) = continuations
        assert continuation.execution_id and continuation.facts["invocation_mode"] == "continuation"
        assert continuation.outcome == (Outcome.COMPLETED.value if conflict_resolved else Outcome.FAILED.value)
    assert git(remote, "rev-parse", branch) == head
    wakes = []
    publisher = build_pr_repair_finalizer(github, store, lambda *args: wakes.append(args) or True)
    if case == "base_moves_during_export":
        assert git(remote, "rev-parse", "main") != live_base
        assert completed.provider_entered and completed.invocation_outcome is InvocationOutcome.FAILED
        assert broker_calls == receipts == wakes == []
        assert journal.available_session(publication) == original_turn
        return

    assert completed.invocation_outcome is InvocationOutcome.COMPLETED, completed.diagnostic
    assert completed.provider_entered == conflict_resolved
    assert broker_calls == ([original_turn] if conflict_resolved else [])
    if case == "head_moves_before_finalize":
        owners = store.issue_publications(repo, number)
        assert [owner.job_id for owner in owners] == [publication.job]
        advanced = git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "Advance PR independently")
        git(remote, "update-ref", f"refs/heads/{branch}", advanced, head)
        monkeypatch.setattr(pr_repair_finalizer, "git_push", lambda **_: pytest.fail("stale conflict repair attempted to push"))

        # Ordinary publication can observe a changed head; a pinned development
        # admission deliberately cannot read another revision.
        stale = publisher.finalize(job_id)

        assert stale.disposition is PRRepairPublicationDisposition.STALE, stale.diagnostic
        assert stale.candidate_sha == "" and stale.retry_error is None
        assert store.get(job_id).state is LocalJobState.SETTLED
        assert store.issue_publications(repo, number) == owners
        assert git(remote, "rev-parse", branch) == advanced
        assert git(remote, "rev-parse", "main") == live_base
        for effect in ("commit", "push", "ci_wake"):
            assert store.get_effect_strict(job_id, completed.execution_incarnation, effect) is None
        assert receipts == wakes == []
        return

    if case in {"base_moves_after_push", "base_moves_after_failed_push"}:
        failed = case == "base_moves_after_failed_push"
        push = pr_repair_finalizer.git_push
        pushes = []
        owners = store.issue_publications(repo, number)
        assert [owner.job_id for owner in owners] == [publication.job]

        def move_base_after_push(**kwargs):
            pushes.append((kwargs["branch"], kwargs["expected_remote_sha"]))
            result = MagicMock(success=False) if failed else push(**kwargs)
            assert result.success != failed
            git(source, "commit", "--allow-empty", "-m", "Advance main after repair push")
            git(source, "push", "origin", "main")
            return result

        monkeypatch.setattr(pr_repair_finalizer, "git_push", move_base_after_push)
        with nullcontext() if failed else fence.development_pr_scope(admission):
            first_readback = publisher.finalize(job_id)
            assert first_readback.disposition is PRRepairPublicationDisposition.PENDING
            assert first_readback.diagnostic == "push outcome is not the exact candidate"
            assert first_readback.retry_error is None
            candidate = first_readback.candidate_sha
            assert candidate != head
            if not failed:
                assert git(remote, "rev-list", "--parents", "-n", "1", branch).split() == [candidate, head, live_base]
            assert git(remote, "rev-parse", "main^") == live_base
            intent = store.get_effect_strict(job_id, completed.execution_incarnation, "push")
            assert intent is not None and intent.state == ("indeterminate" if failed else "pending")

            retry = publisher.finalize(job_id)
            assert retry.disposition is PRRepairPublicationDisposition.STALE, retry.diagnostic
            assert retry.candidate_sha == candidate

        assert pushes == [(f"{candidate}:{branch}", head)]
        assert git(remote, "rev-parse", branch) == (head if failed else candidate)
        assert store.get(job_id).state is LocalJobState.SETTLED
        assert store.get_effect_strict(job_id, completed.execution_incarnation, "push") == intent
        assert store.get_effect_strict(job_id, completed.execution_incarnation, "ci_wake") is None
        assert store.issue_publications(repo, number) == owners
        assert broker_calls == [original_turn]
        assert receipts == wakes == []
        return

    with fence.development_pr_scope(admission):
        repaired = publisher.finalize(job_id)
        if case == "clean_merge":
            assert repaired.disposition is PRRepairPublicationDisposition.PENDING
            assert repaired.diagnostic == "broker repair publication receipt is unconfirmed"
            assert wakes == []
            journal = LeaseJournal(journal.path, "scope", resources)
            publisher = build_pr_repair_finalizer(github, store, lambda *args: wakes.append(args) or True)
            replay = publisher.finalize(job_id)
            assert replay.candidate_sha == repaired.candidate_sha
            repaired = replay
    assert repaired.disposition is PRRepairPublicationDisposition.PUBLISHED, repaired.diagnostic
    assert git(remote, "rev-list", "--parents", "-n", "1", branch).split() == [repaired.candidate_sha, head, live_base]
    assert git(remote, "show", f"{branch}:base-only.txt") == "preserve the live base change"
    expected = "implementation and advanced base" if case == "conflict" else "implementation"
    assert git(remote, "show", f"{branch}:counter.txt") == expected
    assert wakes == [(repo, number, repaired.candidate_sha)]
    assert [receipt.resulting_head for receipt in receipts] == ([repaired.candidate_sha] if case == "conflict" else [])
    if case == "clean_merge":
        assert len(clean_receipts) == 2 and clean_receipts[0] == clean_receipts[1]
        assert journal.available_session(publication) == original_turn
        candidate_tree = git(remote, "rev-parse", f"{repaired.candidate_sha}^{{tree}}")
        with pytest.raises(RuntimeError, match="contradicts the native successor"):
            verify_successor(remote, repaired.candidate_sha, head, candidate_tree)
        merged = git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit-tree", candidate_tree, "-p", live_base, "-p", repaired.candidate_sha, "-m", "Native delivery")
        proof = dict(repository=repo, pr=number, publication_attempt=publication.job, head=repaired.candidate_sha, merge=merged)
        for bad_head in (head, live_base):
            with pytest.raises(BrokerError, match="observed head"):
                journal.authorize_merge_cleanup({**proof, "head": bad_head})
            assert journal.merge_cleanup() is None
        journal.authorize_merge_cleanup(proof)
        restarted = LeaseJournal(journal.path, "scope", resources)
        restarted.authorize_merge_cleanup(proof)
        assert restarted.merge_cleanup() == (original_turn.sandbox, lease.label, "pending")
        with pytest.raises(BrokerError, match="durable intent"):
            restarted.authorize_merge_cleanup({**proof, "head": head})
    else:
        assert clean_receipts == []
