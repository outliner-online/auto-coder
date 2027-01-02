"""Exact ordinary Issue publication and CI repair with a synthetic broker boundary."""

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from auto_coder import local_job_handoff, opensandbox_issue, pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.ci_repair_authority import CIRepairAuthority
from auto_coder.execution_trace import EventKind, get_trace_collector
from auto_coder.issue_dispatch import IssueDispatchGuard
from auto_coder.issue_job_finalizer import PrCreationEvidence
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobState
from auto_coder.local_review_repair import LocalReviewRepairStore, local_review_repair_db_path
from auto_coder.opensandbox_broker import FixtureRequest, LeaseJournal
from auto_coder.opensandbox_broker_transport import BrokerError
from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER, OpenSandboxResult, _Broker
from auto_coder.opensandbox_native_session import Evidence
from auto_coder.opensandbox_session_binding import RepairPublication, RepairSource, SessionPublication
from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer
from auto_coder.pr_repair_dispatch import RepairDisposition, RepairKind
from auto_coder.pr_repair_finalizer import PRRepairPublicationDisposition
from tests.test_issue_job_finalizer import _completed_job, _finalizer, git
from tests.test_opensandbox_broker import resource_profile
from tests.test_z_local_ci_repair_job import Harness, metadata, snapshot

pytestmark = pytest.mark.usefixtures("_use_real_commands", "repair_controller_identity")


@pytest.fixture
def resources(tmp_path, monkeypatch):
    return resource_profile(tmp_path, monkeypatch)


def test_broker_binding_is_exact_expiring_and_single_use(tmp_path, monkeypatch, resources):
    import auto_coder.opensandbox_broker as broker

    monkeypatch.setattr(broker.time, "time", lambda: 1000)
    journal = LeaseJournal(tmp_path / "broker.sqlite", "scope", resources)
    publication = SessionPublication("owner/repo", 41, "a" * 64, "11111111-1111-4111-8111-111111111111", "b" * 40, 17, "issue-41-attempt-1", "c" * 40)
    request = FixtureRequest(publication.job, publication.incarnation, "fixture", 1, branch=publication.ref)
    lease = journal.claim(request, 180)
    journal.prepare_create(lease, resources)
    journal.begin_create(lease, request, resources, durable=True)
    with pytest.raises(BrokerError, match="cannot be bound"):
        journal.bind_session(publication)
    lease = journal.bind(lease, "sandbox-1")
    journal.retain_execd_token(lease, "fixture-token")
    journal.complete_session(request, lease, Evidence("sandbox-1", "thread-1", "turn-1"))
    with pytest.raises(BrokerError, match="cannot be bound"):
        journal.bind_session(publication)
    journal.authorize_retention(lease, "fixture-ack")
    journal.retire_paused(lease, resources, expected="retain-authorized")
    other = replace(request, job_id="d" * 64)
    waiting = journal.claim(other, 180)
    journal.prepare_create(waiting, resources)
    with pytest.raises(BrokerError, match="already reserved"):
        journal.begin_create(waiting, other, resources, durable=True)
    assert journal.retire_unsent(waiting, resources)
    with pytest.raises(BrokerError, match="cannot be bound"):
        journal.bind_session(replace(publication, incarnation="22222222-2222-4222-8222-222222222222"))
    journal.bind_session(publication)
    reopened = LeaseJournal(journal.path, "scope", resources)
    reopened.bind_session(publication)
    with pytest.raises(BrokerError, match="cannot be bound"):
        reopened.bind_session(replace(publication, pr=18))
    next_request = replace(request, job_id="e" * 64, incarnation="22222222-2222-4222-8222-222222222222", repair=RepairSource(publication, publication.head))
    active, _ = reopened.attach_repair(reopened.claim(next_request, 180), publication, reopened.available_session(publication), resources)
    reopened.begin_resume(active, resources)
    reopened.confirm_reactivation(active)
    with pytest.raises(BrokerError, match="unavailable, expired or consumed"):
        reopened.consume_session(replace(publication, head="d" * 40), active)
    monkeypatch.setattr(broker.time, "time", lambda: 1000 + 86400)
    with pytest.raises(BrokerError, match="expired"):
        reopened.consume_session(publication, active)
    monkeypatch.setattr(broker.time, "time", lambda: 1001)
    ready = Barrier(2, timeout=5)

    def claim(ledger):
        ready.wait()
        try:
            return ledger.consume_session(publication, active)
        except BrokerError as exc:
            assert "consumed" in str(exc)
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(claim, [journal, reopened]))
    assert results.count(Evidence("sandbox-1", "thread-1", "turn-1")) == results.count(None) == 1
    with pytest.raises(BrokerError, match="consumed"):
        journal.consume_session(publication, active)


def _legacy_first_repair(path):
    """Represent the first published repair in the frozen #3511 schema."""
    with sqlite3.connect(path) as db:
        db.execute("""UPDATE codex_session SET repair_lease=l.label,repair_turn=l.native_turn,repair_sandbox=l.sandbox_id,
                      repair_publication=l.publication_receipt,expires=1 FROM leases l WHERE l.generation=1""")
        db.execute("DROP INDEX native_generation")
        for column in ("generation", "prior_head", "successor_tree", "native_turn", "publication_receipt"):
            db.execute(f"ALTER TABLE leases DROP COLUMN {column}")
        return db.execute("SELECT publication,thread,turn,repair_turn,repair_sandbox,repair_lease,repair_publication FROM codex_session").fetchone()


@pytest.mark.parametrize("fault", ["partial_schema", "duplicate_field", "legacy_missing", "legacy_ambiguous", "legacy_wrong_sibling", "unspent", "spent", "unacknowledged", "missing", "foreign", "stale", "valid"])
def test_later_lease_requires_exact_predecessor_and_verified_turn(tmp_path, fault, resources):
    publication = SessionPublication("owner/repo", 41, "a" * 64, "11111111-1111-4111-8111-111111111111", "b" * 40, 17, "issue-41-attempt-1", "c" * 40)
    journal = LeaseJournal(tmp_path / "broker.sqlite", "scope", resources)
    initial = FixtureRequest(publication.job, publication.incarnation, "initial", 1, branch=publication.ref)
    original = journal.claim(initial, 180)
    journal.prepare_create(original, resources)
    journal.begin_create(original, initial, resources, durable=True)
    original = journal.bind(original, "sibling")
    journal.retain_execd_token(original, "private")
    journal.complete_session(initial, original, Evidence("sibling", "thread", "initial"))
    journal.authorize_retention(original, "initial-ack")
    journal.retire_paused(original, resources, expected="retain-authorized")
    journal.bind_session(publication)
    first = replace(initial, job_id="d" * 64, incarnation="22222222-2222-4222-8222-222222222222", repair=RepairSource(publication, publication.head))
    lease, _ = journal.attach_repair(journal.claim(first, 180), publication, journal.available_session(publication), resources)
    journal.begin_resume(lease, resources)
    journal.confirm_reactivation(lease)
    journal.consume_session(publication, lease)
    journal.complete_repair(publication, Evidence("sibling", "thread", "first"), lease)
    journal.authorize_retention(lease, "first-ack")
    journal.retire_paused(lease, resources, expected="retain-authorized")
    receipt = RepairPublication(publication.repository, publication.pr, publication.ref, first.job_id, first.incarnation, publication.head, "e" * 40)
    journal.record_repair_publication(receipt)
    source = RepairSource(publication, receipt.resulting_head, history=(receipt,))
    second = replace(initial, job_id="f" * 64, incarnation="33333333-3333-4333-8333-333333333333", repair=source)
    proof = dict(repository="owner/repo", pr=17, publication_attempt=initial.job_id, head=receipt.resulting_head, merge="a" * 40)
    with pytest.raises(BrokerError, match="Stale"):
        journal.claim(replace(second, repair=first.repair), 180)
    for wrong in (replace(receipt, job="0" * 64), replace(receipt, pr=18), replace(receipt, ref="issue-41-attempt-2"), replace(receipt, admitted_head="a" * 40)):
        with pytest.raises(BrokerError, match="conflicting"):
            journal.claim(replace(second, repair=replace(source, history=(wrong,))), 180)
    for replay in (replace(second, job_id=first.job_id), replace(second, incarnation=first.incarnation)):
        with pytest.raises(BrokerError, match="already recorded"):
            journal.claim(replay, 180)
    if fault == "partial_schema":
        with sqlite3.connect(journal.path) as db:
            db.execute("ALTER TABLE leases DROP COLUMN successor_tree")
        with pytest.raises(BrokerError, match="Incomplete repair generation schema"):
            LeaseJournal(journal.path, "scope", resources)
        return
    if fault == "duplicate_field":
        with sqlite3.connect(journal.path) as db:
            db.execute("UPDATE leases SET publication_receipt=? || substr(publication_receipt,2) WHERE generation=1", ('{"pr":17,',))
        with pytest.raises(BrokerError, match="Malformed repair publication receipt"):
            journal.claim(second, 180)
        with pytest.raises(BrokerError, match="Malformed repair publication receipt"):
            journal.authorize_merge_cleanup(proof)
        return
    if fault.startswith("legacy_"):
        _legacy_first_repair(journal.path)
        with sqlite3.connect(journal.path) as db:
            if fault == "legacy_ambiguous":
                db.execute("UPDATE codex_session SET repair_lease='',repair_turn='',repair_sandbox='',repair_publication=''")
            elif fault == "legacy_wrong_sibling":
                db.execute("UPDATE codex_session SET repair_sandbox='other'")
            else:
                db.execute("UPDATE codex_session SET repair_publication=''")
        for _ in range(2):
            reopened = LeaseJournal(journal.path, "scope", resources)
            with pytest.raises(BrokerError, match="consumed"):
                reopened.claim(second, 180)
            with pytest.raises(BrokerError, match="consumed"):
                reopened.authorize_merge_cleanup(proof)
        return
    if fault in {"missing", "foreign", "stale"}:
        with sqlite3.connect(journal.path) as db:
            if fault == "missing":
                db.execute("UPDATE leases SET normal_ack='' WHERE generation=1")
            if fault == "foreign":
                db.execute("UPDATE leases SET lifecycle_label='foreign' WHERE generation=1")
            if fault == "stale":
                db.execute("UPDATE leases SET prior_head=? WHERE generation=1", (receipt.resulting_head,))
        with pytest.raises(BrokerError):
            journal.claim(second, 180)
        with pytest.raises(BrokerError):
            journal.authorize_merge_cleanup(proof)
        return

    ready = Barrier(2, timeout=5)

    def claim(job):
        reopened = LeaseJournal(journal.path, "scope", resources)
        ready.wait()
        try:
            return job, reopened.claim(job, 180)
        except BrokerError as exc:
            assert "cleanup is pending" in str(exc)
            return None

    competitor = replace(second, job_id="0" * 64, incarnation="44444444-4444-4444-8444-444444444444")
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(claim, [second, competitor]))
    assert claims.count(None) == 1
    job, waiting = next(item for item in claims if item)
    prior = journal.available_session(publication)
    with pytest.raises(BrokerError, match="attribution"):
        journal.attach_repair(waiting, publication, replace(prior, earlier_turns=()), resources)
    active, token = journal.attach_repair(waiting, publication, prior, resources)
    assert (active.lifecycle_label, active.sandbox_id, token) == (original.label, "sibling", "private")
    with pytest.raises(BrokerError, match="active lease"):
        journal.authorize_merge_cleanup(proof)
    assert journal.active_disposition(active) == journal.resume_ready
    journal.begin_resume(active, resources)
    journal.confirm_reactivation(active)
    reopened = LeaseJournal(journal.path, "scope", resources)
    if fault == "unspent":
        reopened.retire_paused(active, resources, expected="pending")
        assert reopened.available_session(publication) == prior
        with pytest.raises(BrokerError, match="already recorded"):
            reopened.claim(job, 180)
        reopened.authorize_merge_cleanup(proof)
        assert reopened.merge_cleanup() == ("sibling", original.label, "pending")
        return
    assert reopened.consume_session(publication, active) == prior
    with pytest.raises(BrokerError, match="consumed"):
        journal.consume_session(publication, active)
    for wrong in (Evidence("sibling", "thread", "initial"), Evidence("sibling", "thread", "first"), Evidence("sibling", "foreign", "second"), Evidence("foreign", "thread", "second")):
        with pytest.raises(BrokerError, match="completion"):
            journal.complete_repair(publication, wrong, active)
    if fault != "spent":
        journal.complete_repair(publication, Evidence("sibling", "thread", "second"), active)
    result = replace(receipt, job=job.job_id, incarnation=job.incarnation, admitted_head=receipt.resulting_head, resulting_head="f" * 40)
    if fault != "valid":
        reopened.retire_paused(active, resources, expected="pending")
        with pytest.raises(BrokerError):
            reopened.record_repair_publication(result)
        with pytest.raises(BrokerError, match="consumed"):
            reopened.available_session(publication)
        with pytest.raises(BrokerError, match="consumed"):
            reopened.authorize_merge_cleanup(proof)
        return
    journal.authorize_retention(active, "second-ack")
    journal.retire_paused(active, resources, expected="retain-authorized")
    for wrong in (replace(result, pr=18), replace(result, incarnation=receipt.incarnation), replace(result, resulting_head=publication.head), replace(result, resulting_head="0" * 40), replace(result, admitted_head=publication.head)):
        with pytest.raises(BrokerError):
            reopened.record_repair_publication(wrong)
    reopened.record_repair_publication(result)
    assert journal.available_session(publication).history == ("initial", "first", "second")
    third = replace(initial, job_id="1" * 64, incarnation="55555555-5555-4555-8555-555555555555", repair=RepairSource(publication, result.resulting_head, history=(receipt, result)))
    third_lease = journal.claim(third, 180)
    assert third_lease == reopened.active()


FORMAT_PATH = "client/e2e/core/clm-caret-line-alignment-ef69c14b.spec.ts"
FORMATTED = 'if (!(node instanceof Text)) {\n    throw new Error("Expected plain editable text");\n}\n'


def _operator_cli(monkeypatch, tmp_path, source, github, store, slots, stopped, published, current_ci, broker_calls, *, ordinary_replay=None):
    from click.testing import CliRunner

    from auto_coder import cli_commands_main as commands
    from auto_coder.cli import main
    from auto_coder.llm_backend_config import active_repo_context
    from auto_coder.operator_followup import ci_followup_attempt, ci_followup_input
    from auto_coder.util.github_action import DetailedChecksResult
    from tests.test_dashboard_observability import _mounted_detail

    monkeypatch.chdir(source)
    config_file = tmp_path / "llm_config.toml"
    default_config = '[backend]\ndefault = "codex"\n'
    config_file.write_text(f"{default_config}[backends.{OPENSANDBOX_PROVIDER}]\nenabled = false\n")
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(config_file))
    monkeypatch.setattr(commands, "create_controller_client", lambda *_a, **_kw: github)
    monkeypatch.setattr("auto_coder.auth_utils.verify_github_access", lambda *_a, **_kw: True)
    monkeypatch.setattr("auto_coder.cli.check_for_updates_and_restart", lambda: None)
    monkeypatch.setattr("auto_coder.cli.record_startup_options", lambda *_: None)
    for name in ("setup_logger", "setup_progress_footer_logging", "start_health_monitoring"):
        monkeypatch.setattr(commands, name, lambda *_a, **_kw: None)
    monkeypatch.setattr(commands, "check_backend_prerequisites", lambda *_: pytest.fail("Follow-up consulted a local backend executable"))
    monkeypatch.setattr("auto_coder.automation_engine.AutomationEngine._get_implementation_slots", lambda *_: slots)
    github.get_pr_details.side_effect = lambda pr: pr
    monkeypatch.setattr(pr_processor, "current_ci_failure_authority", current_ci)

    def offline_checks(status, repository, *, github_client):
        assert (status.ids, repository, github_client) == ([303], "owner/repo", github)
        return DetailedChecksResult(failed_checks=[{"name": "fixture-test", "job_id": 303}])

    monkeypatch.setattr(pr_processor, "get_detailed_checks_from_history", offline_checks)
    receipt = tmp_path / "operator.json"
    args = ["--force", "process-issues", "--repo", "owner/repo", "--only", "https://github.com/owner/repo/pull/17", "--retry", "--no-auto-merge", "--disable-webhook", "--result-file", str(receipt)]
    instruction = "The second failure is in the later.txt check."
    followup_args = [*args, "--cloud-followup", stopped.job_id, "-"]
    attempt = ci_followup_attempt(stopped.job_id)
    cli = CliRunner()

    def run_cli(arguments, message=instruction):
        # CliRunner runs in-process. Give each command its own repository configuration context.
        with active_repo_context(None):
            return cli.invoke(main, arguments, input=message, catch_exceptions=False)

    prior_calls = len(broker_calls)
    pr_reads = github.get_pull_request_metadata_strict.call_count
    disabled = run_cli(followup_args)
    assert disabled.exit_code == 1 and "no longer enabled as OpenSandbox" in disabled.output
    assert github.get_pull_request_metadata_strict.call_count == pr_reads
    assert not receipt.exists() and len(broker_calls) == prior_calls
    assert store.pr_repair_for_attempt("owner/repo", 17, LocalJobKind.PR_CI_FAILURE, attempt) is None
    config_file.write_text(default_config)

    def invoke(arguments, message=instruction):
        run = run_cli(arguments, message)
        assert run.exit_code == 0, run.output
        return json.loads(receipt.read_text())

    read_pr = github.get_pull_request_metadata_strict.side_effect

    def moved_revision(changed, *args):
        live = read_pr(*args)
        return {**live, changed: {**live[changed], "sha": "a" * 40}}

    trace = get_trace_collector()
    for changed in ("head", "base"):
        trace.clear()
        with monkeypatch.context() as mismatch:
            mismatch.setattr(github.get_pull_request_metadata_strict, "side_effect", lambda *args, field=changed: moved_revision(field, *args))
            refused = invoke(followup_args)
            assert refused["target_outcome"] == "deferred" and "exact head and base" in refused["target_reason"], changed
        events = trace.get_snapshot(repository="owner/repo", item_type="pr", item_number=17).events
        assert any(event.stage_id == "pr.repair-delegation" and event.facts.get("admission_status") == "deferred" and event.facts.get("job_id") == stopped.job_id for event in events)
        assert len(broker_calls) == prior_calls
        assert store.pr_repair_for_attempt("owner/repo", 17, LocalJobKind.PR_CI_FAILURE, attempt) is None

    @contextmanager
    def green_ci(*_args, **_kwargs):
        yield CIRepairAuthority(False, "No current terminal CI failure", published["head"]["sha"])

    with monkeypatch.context() as green:
        green.setattr(pr_processor, "current_ci_failure_authority", green_ci)
        refused = invoke(followup_args)
    assert refused["target_outcome"] == "deferred" and "No current terminal CI failure" in refused["target_reason"]
    assert len(broker_calls) == prior_calls
    assert store.pr_repair_for_attempt("owner/repo", 17, LocalJobKind.PR_CI_FAILURE, attempt) is None

    def send(predecessor, message, outcome):
        trace.clear()
        accepted = invoke([*args, "--cloud-followup", predecessor.job_id, "-"], message)
        assert accepted["target_outcome"] == "deferred" and "fresh PR validation" in accepted["target_reason"]
        job = store.pr_repair_for_attempt("owner/repo", 17, LocalJobKind.PR_CI_FAILURE, ci_followup_attempt(predecessor.job_id))
        assert job is not None and job.state is LocalJobState.SETTLED and job.invocation_outcome is outcome, (accepted, job)
        assert job.backend_name == predecessor.backend_name == OPENSANDBOX_PROVIDER
        assert accepted["configured_primary_backend"] == OPENSANDBOX_PROVIDER
        assert job.source_commit == published["head"]["sha"]
        assert ci_followup_input(job) == (predecessor.job_id, message)
        assert store.get(predecessor.job_id) == predecessor
        events = trace.get_snapshot(repository="owner/repo", item_type="pr", item_number=17).events
        starts = [event for event in events if event.kind == EventKind.EXECUTION_STARTED.value and event.stage_id == "pr.execution"]
        assert len(starts) == 1
        admitted = next(event for event in events if event.stage_id == "pr.repair-delegation" and event.facts.get("admission_status") == "admitted" and event.facts.get("job_id") == job.job_id)
        ran = next(event for event in events if event.stage_id == "llm.local-execution" and event.outcome == "completed" and event.facts.get("invocation_id") == job.execution_incarnation and event.facts.get("invocation_mode") == "continuation")
        finished = next(event for event in events if event.kind == EventKind.EXECUTION_FINISHED.value)
        assert starts[0].execution_id == admitted.execution_id == ran.execution_id == finished.execution_id
        assert starts[0].sequence < admitted.sequence < ran.sequence < finished.sequence
        with patch("auto_coder.dashboard.ui") as ui:
            diagram = _mounted_detail(ui, "pr", 17, "owner/repo")
            assert "local repair admission" in diagram and f"Local LLM call: {OPENSANDBOX_PROVIDER}" in diagram
        return job

    first = send(stopped, instruction, InvocationOutcome.CANNOT_FIX if ordinary_replay else InvocationOutcome.COMPLETED)
    config_file.write_text(f"{default_config}[backends.{OPENSANDBOX_PROVIDER}]\nenabled = true\n")
    duplicate = invoke(followup_args)
    assert duplicate["target_outcome"] == "deferred" and "Reconcile" in duplicate["target_reason"]
    assert len(broker_calls) == prior_calls + 1
    if ordinary_replay:
        ordinary_replay(first)
        assert len(broker_calls) == prior_calls + 1
        assert not store.unsettled_pr_repair("owner/repo", 17)
        send(first, "Use the current diagnostic to update later.txt.", InvocationOutcome.COMPLETED)
        assert len(broker_calls) == prior_calls + 2


REVIEW_REPLIES = {
    "review_no_edit": "ACTION_SUMMARY: Declined the mandatory production-bundle test. No changes were needed.",
    "review_specification_gap": "ACTION_SUMMARY: The adopted requirement omits the requested behavior. See the specification-change proposal for owner review.",
    "review_other_reply": "REQ-004 の既存のエディター操作を確認しました。",
    "review_empty_refusal": "CANNOT_FIX",
}
REVIEW_WIRE_FAILURES = {
    "review_missing_completion": "model",
    "review_missing_receipt": "handoff",
    "review_missing_confirmation": "handoff",
    "review_collection_fault": "collection",
    "review_acceptance_failure": "acceptance",
}
LOST_RETENTION_RECEIPTS = {"review_lost_retention_receipt", "ci_lost_retention_receipt"}
LOST_CONFIRMATIONS = {"review_missing_confirmation", "ci_missing_confirmation"}


def _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, publication, first, resources, *, no_change=False, refusal=False, wire_case="", worker_execute=None):
    """Exercise the broker with only lifecycle, executor transport and model offline."""
    import asyncio
    import json
    import socket
    import subprocess
    from contextlib import asynccontextmanager, redirect_stdout
    from io import BytesIO, StringIO
    from queue import Queue
    from struct import pack as pack_struct

    from auto_coder import opensandbox_broker as broker
    from auto_coder import opensandbox_broker_payload as payload
    from auto_coder.opensandbox_issue import _import_changes

    settings = broker.Settings(
        tmp_path / "unused",
        os.getuid(),
        os.getuid(),
        tmp_path,
        "offline",
        tmp_path / "unused",
        request["image"],
        publication.repository,
        publication.issue,
        publication.source,
        tmp_path / "unused",
        tmp_path,
        "fixture",
        "baseline.txt",
        40000,
        60000,
        7200,
        resources,
        retain_codex_session=True,
        repair_test_case="value.txt",
        controller_version="codex-cli 0.179.0",
    )
    parsed = FixtureRequest.parse(request, settings)
    assert parsed.repair.publication == publication
    later = bool(parsed.repair.history)
    if parsed.repair.successor_tree:
        assert request["successor_paths"] == [FORMAT_PATH]
    else:
        assert later and "successor_paths" not in request and parsed.repair.head == parsed.repair.history[-1].resulting_head
    turn_ids = tuple(f"turn-{index}" for index in range(1, len(parsed.repair.history) + 2))
    expected = Evidence(first.sandbox_id, "thread-1", turn_ids[-1], turn_ids[:-1])
    head = parsed.repair.head
    assert head != publication.head and head == git(workspace, "rev-parse", "HEAD")
    sibling = tmp_path / "retained" / request["job_id"]
    sibling.mkdir(parents=True)
    checkout = sibling / "checkout"
    events = []

    async def offline(*_args, **_kwargs):
        pass

    class Lifecycle:
        require_auth = staticmethod(offline)

        async def resume(self, identifier, image, label):
            assert (identifier, image, label) == (first.sandbox_id, settings.image, first.label)
            events.append("resume")

        async def endpoint(self, identifier, port):
            assert identifier == first.sandbox_id
            return "127.0.0.1:43111/proxy/44772" if port == 44772 else "127.0.0.1:43112"

        async def pause(self, identifier, image, label):
            assert (identifier, image, label) == (first.sandbox_id, settings.image, first.label)
            events.append("pause")

    class Executor:
        def __init__(self, _client, _endpoint, token):
            assert token == "fixture-capability"

        require_auth = start_background = staticmethod(offline)

        async def upload_source(self, path, stream):
            (sibling / Path(path).name).write_bytes(stream.read())

        async def snapshot(self, argv, emit, *, uid):
            mode, _, revision, argument = argv[-4:]
            assert revision == head
            with redirect_stdout(StringIO()) as out:
                if mode == "prepare":
                    assert later and uid == 1000
                    payload._prepare(sibling, revision, frozenset(json.loads(argument)), wire=True)
                    assert git(checkout, "rev-parse", "HEAD") == head
                    assert (checkout / "counter.txt").read_text() == (workspace / "counter.txt").read_text()
                    events.append("checkout")
                elif mode == "prepare-successor":
                    assert uid == 1000
                    disposable, parent, tree = json.loads(argument)
                    assert (parent, tree) == (parsed.repair.parent, git(workspace, "rev-parse", "HEAD^{tree}"))
                    payload._prepare(sibling, revision, frozenset(disposable), wire=True, parent=parent, successor_tree=tree)
                    assert git(checkout, "rev-parse", "HEAD") == head
                    assert git(checkout, "rev-list", "--all") == head
                    assert git(checkout, "remote") == ""
                    assert (checkout / FORMAT_PATH).read_text() == FORMATTED + ("\n" if later else "")
                    events.append("checkout")
                else:
                    assert mode == "collect" and uid == 0
                    if wire_case == "review_collection_fault":
                        emit("invalid snapshot\n")
                        return
                    payload._emit_snapshot(payload._snapshot(checkout, head, frozenset(), set(), set()))
            emit(out.getvalue())

        async def command(self, argv, **_options):
            if argv[-1] == "--version":
                return "codex-cli 0.179.0"
            if argv[-1] == "--help":
                return "--listen <URL>\n--ws-auth <MODE>\n--ws-token-sha256 <HASH>"
            mode, _, revision, argument = argv[-4:]
            assert revision == head
            if mode == "resources":
                return "[200000,100000,6442450944,0,0]"
            if mode == "verify-instance":
                assert argument == first.label
            elif mode == "codex-distribution":
                return json.dumps("/usr/local/bin/codex")
            elif mode == "test":
                assert argument == "value.txt"
                events.append("acceptance")
                return str(subprocess.run(["bash", "scripts/test.sh", argument], cwd=checkout).returncode)
            elif mode == "read-changes":
                return json.dumps(payload._read_slice(checkout, revision, *json.loads(argument)))
            else:
                assert mode in ("init", "executor-home")

    @asynccontextmanager
    async def relay(_port):
        yield "offline"

    async def model(*_args, turn_factory):
        turn = turn_factory(None, None, None, None)
        assert turn.prior == expected
        assert turn.current.sandbox == first.sandbox_id
        turn.before_resume()
        events.append("turn")
        if wire_case == "review_missing_completion":
            return REVIEW_REPLIES["review_no_edit"]
        empty_wire = wire_case in LOST_RETENTION_RECEIPTS | LOST_CONFIRMATIONS | {"review_missing_receipt", "review_unrun_acceptance", "ci_wire_no_change"}
        if not no_change and wire_case not in REVIEW_REPLIES and not empty_wire:
            (checkout / ("later.txt" if later else "counter.txt")).write_text("partial\n" if refusal else "3\n" if later else "2\n")
        turn.current.thread, turn.current.turn = turn.prior.thread, f"turn-{len(turn_ids) + 1}"
        if empty_wire and wire_case.startswith("review"):
            return REVIEW_REPLIES["review_no_edit"]
        if wire_case == "review_same_summary_with_edit":
            return REVIEW_REPLIES["review_no_edit"]
        if wire_case == "review_refusal_with_edits":
            return "CANNOT_FIX"
        if empty_wire:
            return "NO_CHANGE"
        return REVIEW_REPLIES.get(wire_case, "CANNOT_FIX" if refusal else "ACTION_SUMMARY: Repaired counter")

    monkeypatch.setattr(broker, "Execd", Executor)
    monkeypatch.setattr(broker, "executor_relay", relay)
    monkeypatch.setattr(broker, "require_executor_auth", offline)
    monkeypatch.setattr(broker, "run_codex", model)
    spool = BytesIO()
    output = ""

    async def handoff(result):
        nonlocal output
        assert result["source_commit"] == head and result["turn_completed"] is True
        output = result["output"]
        spool.seek(0)
        _import_changes(workspace, spool.read, lambda: None, allow_empty=refusal or no_change)
        return "repair-ack"

    # Reproduce the exact pre-upgrade lease schema, retaining private rows.
    journal.bind_closed_bridge(first, "attachment-digest", fresh=not later)
    with sqlite3.connect(journal.path) as db:
        if not later:
            db.execute("ALTER TABLE leases DROP COLUMN repair_head")
        original = db.execute("SELECT * FROM codex_session").fetchone()
    reopened = LeaseJournal(journal.path, "scope", resources)
    reopened.bind_closed_bridge(first, "attachment-digest", fresh=False)
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT * FROM codex_session").fetchone() == original
        if not later:
            assert db.execute("SELECT disposition,normal_ack,repair_head FROM leases").fetchall() == [("accepted-retained", "fixture-ack", "")]
    service = broker.Broker(settings, None, Lifecycle(), reopened)
    if wire_case:

        async def exchange():
            peer = _Broker(str(settings.socket_path), os.getuid(), settings.image)
            identity = {key: request[key] for key in ("protocol", "job_id", "execution_incarnation", "source_commit", "image")}
            # Keep peer identity and byte transport in-process. The actual
            # worker and broker own every frame, challenge and completion.
            loop = asyncio.get_running_loop()
            operations = []

            class Peer:
                def getsockopt(self, level, option, size):
                    assert (level, option) == (socket.SOL_SOCKET, socket.SO_PEERCRED)
                    credentials = pack_struct("iII", os.getpid(), os.getuid(), os.getgid())
                    assert len(credentials) == size
                    return credentials

            class BrokerStream(Peer):
                drain = staticmethod(offline)

                def __init__(self, stream):
                    self.stream = stream

                def get_extra_info(self, name):
                    assert name == "socket"
                    return self

                def write(self, data):
                    if b'"confirm":' in data:
                        if wire_case == "review_missing_receipt":
                            self.close()
                            raise BrokenPipeError("fixture lost the completion receipt")
                        self.stream.confirmation = bytes.fromhex(json.loads(data[4:])["confirm"])
                    if self.stream.confirmation and wire_case in LOST_RETENTION_RECEIPTS and b'"cleanup_confirmed": true' in data:
                        self.close()
                        raise BrokenPipeError("fixture lost the final retention receipt")
                    self.stream.outgoing.put(data)

                def close(self):
                    self.stream.outgoing.put(b"")

            class WorkerStream(Peer):
                pending = b""
                confirmation = b""

                def __init__(self):
                    self.outgoing = Queue()

                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    self.shutdown(socket.SHUT_WR)

                def connect(self, path):
                    assert path == peer.path

                    def accept():
                        self.reader = asyncio.StreamReader()
                        server = service if not operations else broker.Broker(settings, None, Lifecycle(), LeaseJournal(journal.path, "scope", resources))
                        operations.append(asyncio.create_task(server.connection(self.reader, BrokerStream(self))))

                    loop.call_soon_threadsafe(accept)

                def settimeout(self, seconds):
                    self.timeout = min(seconds, 5)

                def sendall(self, data):
                    if wire_case not in LOST_CONFIRMATIONS or data != self.confirmation:
                        loop.call_soon_threadsafe(lambda: self.reader.feed_data(data))

                def recv(self, size):
                    if not self.pending:
                        self.pending = self.outgoing.get(timeout=self.timeout)
                    result, self.pending = self.pending[:size], self.pending[size:]
                    return result

                def shutdown(self, how):
                    assert how == socket.SHUT_WR
                    loop.call_soon_threadsafe(lambda: self.reader.feed_eof())

            class OfflineSocket:
                def __getattr__(self, name):
                    return getattr(socket, name)

                def socket(self, family, kind):
                    assert (family, kind) == (socket.AF_UNIX, socket.SOCK_STREAM)
                    return WorkerStream()

            with monkeypatch.context() as endpoint:
                endpoint.setattr(opensandbox_issue, "socket", OfflineSocket())
                with ThreadPoolExecutor(max_workers=1) as executor:
                    worker = executor.submit(worker_execute, peer, request, workspace, identity, pack, 7200)
                    try:
                        while not worker.done():
                            await asyncio.sleep(0.01)
                        return worker.result()
                    finally:
                        await asyncio.wait_for(asyncio.gather(*operations), 5)
                        assert len(operations) == (2 if wire_case in LOST_RETENTION_RECEIPTS else 1)

        result = asyncio.run(exchange())
        acceptance = wire_case in {"review_wire_changed", "review_same_summary_with_edit", "ci_wire_changed"}
        assert events == ["resume", "checkout", "turn", *(["acceptance"] if acceptance else []), "pause"]
        return result

    result = asyncio.run(service._run(parsed, spool, pack, handoff))
    assert result["status"] == "completed" and result["source_commit"] == head
    assert events == ["resume", "checkout", "turn", *([] if no_change or refusal else ["acceptance"]), "pause"]
    assert output == ("CANNOT_FIX" if refusal else "ACTION_SUMMARY: Repaired counter")
    if no_change:
        assert reopened.available_session(publication).history == (*turn_ids, f"turn-{len(turn_ids) + 1}")
    else:
        assert (workspace / ("later.txt" if later else "counter.txt")).read_text() == ("partial\n" if refusal else "3\n" if later else "2\n")
        with pytest.raises(BrokerError, match="consumed"):
            reopened.available_session(publication)
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT publication FROM codex_session").fetchone() == (json.dumps(vars(publication), sort_keys=True),)
        assert db.execute("SELECT sandbox,thread,turn,used FROM codex_session").fetchone() == (first.sandbox_id, "thread-1", "turn-1", len(turn_ids))
        assert db.execute("SELECT sandbox_id,native_turn FROM leases WHERE generation=1").fetchone() == (first.sandbox_id, "turn-2")
        assert db.execute("SELECT repair_head FROM leases WHERE job=?", (request["job_id"],)).fetchone() == (head,)
    return expected, OpenSandboxResult(output, durable_session=True)


def _verify_wire_review(tmp_path, job, request, discussion, source, head, *, unchanged):
    from auto_coder.durable_repair_allowance import GenerationLifecycleState, RepairAllowanceLedger
    from auto_coder.local_review_validation import LocalRepairVerificationStore, run_pending_local_repair_verification
    from auto_coder.review_thread_validation import ClaimedReviewThread

    ledger = RepairAllowanceLedger()
    generation = ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number).get_outstanding_generation()
    assert generation.generation_id == job.owner_generation
    assert generation.lifecycle_state is GenerationLifecycleState.PENDING_REVALIDATION
    assert generation.covered_blocker_ids == request.feedback_identities
    verification_store = LocalRepairVerificationStore(tmp_path / "wire-review-verification.sqlite3")
    publish = MagicMock(return_value=True)
    response = json.dumps({"thread_dispositions": [{"thread_id": discussion.id, "status": "STILL_VALID", "rationale": "Verified the original scope", "evidence": "Checked counter.txt at the exact observed head"}]})
    target = ClaimedReviewThread(
        thread_id=discussion.id,
        root_comment_database_id=discussion.comments[0].database_id,
        root_author_login=discussion.comments[0].author_login,
        original_finding=discussion.comments[0].body,
    )
    checkout = tmp_path / f"verification-{head}"
    if not unchanged:
        git(source, "worktree", "add", "--detach", str(checkout), head)

    with patch("auto_coder.local_review_validation.run_llm_prompt", return_value=response) as reviewer:

        def evaluate():
            return run_pending_local_repair_verification(
                request.repository,
                request.pr_number,
                head,
                base_sha=request.scoped_base_sha,
                select_threads=lambda: (target,),
                linked_issue_contract=lambda: "REQ-004: Exercise the real editor interaction path.",
                worktree=lambda: nullcontext(checkout),
                publish=publish,
                head_is_current=lambda: True,
                ledger=ledger,
                verification_store=verification_store,
                backend_manager=object(),
            )

        report = evaluate()
        if unchanged:
            replay = evaluate()
            reviewer.assert_not_called()
            assert replay.unverified_local_repairs == report.unverified_local_repairs
            assert not report.thread_dispositions
            (unverified,) = report.unverified_local_repairs
            assert unverified.blocker_id == request.feedback_identities[0]
            assert "local correction produced no new commit" in unverified.reason
            assert ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number).get_outstanding_generation() == generation
        else:
            reviewer.assert_called_once()
            assert reviewer.call_args.kwargs["is_noedit"] is True
            assert head in reviewer.call_args.args[0]
            assert not report.unverified_local_repairs
            assert [(item.thread_id, item.status) for item in report.thread_dispositions] == [(discussion.id, "STILL_VALID")]
            assert ledger.get_snapshot("https://api.github.com", request.repository, request.pr_number).get_outstanding_generation() is None
    publish.assert_called_once()
    assert verification_store.get(generation.generation_id, head).published is True


def _assert_conflict_refused_after_authority_drift(case, store, published, github, source, remote, monkeypatch, continuous):
    import subprocess

    from auto_coder.local_job_handoff import LocalJobOffer, LocalJobStore, PRRepairAdmission

    repo = "owner/repo"
    store = LocalJobStore(store.path)
    head = published["head"]
    (source / "counter.txt").write_text("conflicting base change\n")
    git(source, "add", "counter.txt")
    git(source, "commit", "-m", "Conflicting base")
    git(source, "push", "origin", "main")
    base = git(remote, "rev-parse", "main")
    conflict = subprocess.run(["git", "merge-tree", "--write-tree", head["sha"], base], cwd=remote, capture_output=True, text=True)
    assert conflict.returncode == 1 and "CONFLICT" in conflict.stdout and "counter.txt" in conflict.stdout
    published["base"]["sha"] = base
    published.update(merged=False, mergeable=False, mergeable_state="dirty")
    github.api_for.return_value.pulls.get.return_value = published
    github.get_branch_tip_sha_strict.return_value = base
    with (
        monkeypatch.context() as drift,
        pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(store, "execution-17")),
        patch.object(pr_processor, "_resolve_cloud_task_origin") as lookup,
        patch.object(pr_processor, "_delegate_cloud_merge_conflict_repair_result") as send,
        patch.object(pr_processor, "_checkout_pr_branch") as checkout,
        patch("auto_coder.local_pr_repair_job.offer_local_pr_repair_job") as offer_job,
    ):
        if continuous:
            if case == "conflict_removed":
                drift.delenv("AUTO_CODER_OPENSANDBOX_SOCKET")
            else:
                drift.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(source.parent / "different.sock"))
        else:
            retained = IssueDispatchGuard.inspect_local_job_authority
            if case == "conflict_removed":
                drift.setattr(IssueDispatchGuard, "inspect_local_job_authority", lambda *_: None)
            else:
                drift.setattr(IssueDispatchGuard, "inspect_local_job_authority", lambda *args: replace(retained(*args), provider="codex"))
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
        assert route.disposition is pr_processor.ReviewRepairRouteDisposition.CLOUD
        assert route.backend_name == OPENSANDBOX_PROVIDER
        assert route.source_role and route.source_role.pr_number == 17
        config.assert_not_called()
    assert opensandbox_issue.opensandbox_conflict_blocked(repo, 17)
    assert not opensandbox_issue.opensandbox_conflict_blocked(repo, 18, store)
    empty = LocalJobStore(store.path.parent / "empty.sqlite")
    assert opensandbox_issue.opensandbox_conflict_blocked(repo, 17, empty)
    assert not opensandbox_issue.opensandbox_conflict_blocked(repo, 18, empty)
    with patch.object(local_job_handoff, "default_local_job_db_path", return_value=source.parent / "missing.sqlite3"), patch("auto_coder.workflow_pr_binding.WorkflowPrBindingRepository", pr_processor.WorkflowPrBindingRepository):
        assert pr_processor._conflict_ownership_deferral(repo, 17).disposition is RepairDisposition.DEFERRED
        assert pr_processor._conflict_ownership_deferral(repo, 18) is None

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


_EXPORT_DRIFT = (
    "ci_export_head",
    "ci_export_base",
    "ci_export_adoption",
    "ci_export_healed",
    "ci_export_generation",
    "review_export_discussion",
    "review_export_adoption",
    "review_export_head",
    "review_export_base",
    "review_export_draft",
    "ci_export_closed",
    "ci_export_owner",
    "ci_export_draft",
)


@pytest.mark.parametrize(
    "case,advanced",
    [
        (case, False)
        for case in (
            "continuous_ci",
            "continuous_review",
            "continuous_conflict_removed",
            "continuous_conflict_changed",
            "continuous_ci_export_route",
            "continuous_review_export_route",
            "continuous_ci_export_generation",
            "success",
            "retry",
            "stale_publication",
            "moved_head",
            "unknown_execution",
            "ci_refusal",
            "review",
            "review_refusal",
            "conflict_removed",
            "conflict_changed",
            *_EXPORT_DRIFT,
        )
    ]
    + [
        (case, True)
        for case in (
            "second",
            "operator_followup",
            "operator_repeat",
            "later_revoked",
            "later_wrong_role",
            "second_review",
            "second_review_lost",
            "second_formatter",
            "reused_ci",
            "stale_ci",
            "lost_receipt",
            "corrupt_result",
            "formatter",
            "ci_refusal",
            "review_formatter",
            "review_refusal",
            "review_hook_rewrite",
            *REVIEW_REPLIES,
            "review_wire_changed",
            "review_same_summary_with_edit",
            "review_refusal_with_edits",
            "review_unrun_acceptance",
            "review_lost_retention_receipt",
            "review_to_review",
            "ci_wire_no_change",
            "ci_lost_retention_receipt",
            "ci_missing_confirmation",
            *REVIEW_WIRE_FAILURES,
            "stale_result",
            "foreign",
            "concurrent",
            "wrong_tree",
            "merge",
            "wrong_parent",
            "multiple",
            "unavailable",
            *_EXPORT_DRIFT,
        )
    ],
)
@pytest.mark.usefixtures("_use_real_sleep")
def test_confirmed_issue_publication_controls_normal_ci_runner_and_repair_publisher(tmp_path, monkeypatch, case, advanced, resources):
    from auto_coder import cloud_pr_followup
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts

    for key, value in {
        "AUTO_CODER_OPENSANDBOX_SOCKET": str(tmp_path / "fixture.sock"),
        "AUTO_CODER_OPENSANDBOX_BROKER_UID": "1001",
        "AUTO_CODER_OPENSANDBOX_IMAGE": "fixture@sha256:" + "e" * 64,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)

    continuous = case.startswith("continuous_")
    if continuous:
        case = case.removeprefix("continuous_")
        if case == "ci":
            case = "success"

    def initial(_store, _job, workspace, _prompt):
        (workspace / "counter.txt").write_text("1\n")
        if advanced:
            (workspace / FORMAT_PATH).parent.mkdir(parents=True)
            (workspace / FORMAT_PATH).write_text('if (!(node instanceof Text)) throw new Error("Expected plain editable text");\n')
            (workspace / "scripts").mkdir()
            accepted_value = 1 if case in REVIEW_REPLIES or case in {"review_missing_receipt", "review_acceptance_failure", "review_to_review"} else 2
            (workspace / "scripts/test.sh").write_text(f'test "$(cat counter.txt)" = {accepted_value} && test "$(cat "$1")" = original\n')
        return OpenSandboxResult("ACTION_SUMMARY: Implemented counter", durable_session=True)

    branch = "issue-41-attempt-0" if advanced else "issue-41-attempt-2" if case == "retry" else "issue-41-attempt-1"
    source, remote, store, slots, initial_job = _completed_job(
        tmp_path, backend_name=OPENSANDBOX_PROVIDER, work_branch=branch, provider=initial, default_stores=case in {"retry", "operator_followup", "operator_repeat"}, attempt="2" if case == "retry" else None, opensandbox_route=_Broker.configured().route("owner/repo") if continuous else ""
    )
    config_path = tmp_path / "llm_config.toml"
    config_path.write_text('[backend]\norder = ["codex"]\n')
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(config_path))
    record = store.get(initial_job.job_id)
    assert record is not None
    journal = LeaseJournal(tmp_path / "broker.sqlite", "scope", resources)
    initial_request = FixtureRequest(record.job_id, record.execution_incarnation, "fixture", 1, branch=branch)
    lease = journal.claim(initial_request, 180)
    journal.prepare_create(lease, resources)
    journal.begin_create(lease, initial_request, resources, durable=True)
    lease = journal.bind(lease, "sandbox-1")
    journal.retain_execd_token(lease, "fixture-capability")
    journal.complete_session(initial_request, lease, Evidence("sandbox-1", "thread-1", "turn-1"))
    journal.authorize_retention(lease, "fixture-ack")
    journal.retire_paused(lease, resources, expected="retain-authorized")
    published = {}
    creates = []

    def create(*_):
        if case == "retry":
            return PrCreationEvidence("unknown", "Lost create response")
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
        assert len(creates) == 1
        assert finalizer._binding_store("owner/repo").get_by_pr(17).binding.pr_number == 17
        assert git(remote, "rev-parse", branch) == binding.head
        bindings.append(binding)
        journal.bind_session(binding)

    monkeypatch.setattr(_Broker, "bind_session", bind)
    result = finalizer.finalize(record.job_id)
    if case == "retry":
        from tests.test_issue_pr_creation_retry import HOST, invoke_retry

        assert result.disposition == "pending" and bindings == []
        head = git(remote, "rev-parse", branch)
        operator = SimpleNamespace(issue_publication_operator_strict=lambda repo: HOST if repo == record.repository else None)
        outcome = invoke_retry(monkeypatch, store.get(record.job_id), head, published, creates, "success", operator_client=operator)
        assert outcome.disposition == "published", outcome.diagnostic
        assert record.upstream_attempt == "2"
        assert json.loads(store.get_effect_strict(record.job_id, record.execution_incarnation, "pr_create_retry").evidence)[0]["operator"] == HOST
        assert len(creates) == 1 and creates[0]["head"] == branch
        assert git(remote, "rev-parse", branch) == head
        assert store.get(record.job_id).execution_incarnation == record.execution_incarnation
        assert store.get_effect(record.job_id, record.execution_incarnation, "opensandbox_session").evidence == f"17:{head}"
        result = finalizer.finalize(record.job_id)
        case = "success"
    if case == "stale_publication":
        assert result.disposition == "pending" and bindings == []
        assert store.get_effect(record.job_id, record.execution_incarnation, "pr").state == "pending"
        assert store.get_effect(record.job_id, record.execution_incarnation, "opensandbox_session").state == "pending"
        assert store.get_effect(record.job_id, record.execution_incarnation, "association") is None
        return
    assert result.disposition == "published", result.diagnostic
    assert len(bindings) == 1

    if advanced or case == "moved_head":
        git(source, "fetch", "origin", branch)
        git(source, "switch", "--detach", "FETCH_HEAD")
        if advanced:
            (source / FORMAT_PATH).write_text(FORMATTED)
        git(source, "-c", "user.name=actions-user", "commit", "-a", "--allow-empty", "-m", "Auto-fix: Format code with dprint")
        git(source, "push", "origin", f"HEAD:refs/heads/{branch}")
        published["head"]["sha"] = git(remote, "rev-parse", branch)
    head = published["head"]["sha"]

    github = MagicMock()
    if advanced or case == "moved_head":
        import httpx

        from auto_coder.util.gh_cache import GitHubClient

        parent = bindings[0].head
        tree = git(remote, "rev-parse", f"{head}^{{tree}}")
        previous = git(remote, "rev-parse", f"{parent}^{{tree}}")

        def compare(method, url, **kwargs):
            assert method == "GET" and url == f"https://api.github.com/repos/owner/repo/compare/{parent}...{head}"
            assert kwargs["headers"]["Cache-Control"] == "no-cache" and kwargs["follow_redirects"] is False
            if case == "unavailable":
                raise RuntimeError("Offline native compare refused")
            if case == "concurrent":
                published["head"]["ref"] = "another-branch"
            if case == "foreign":
                published["head"]["repo"] = {"full_name": "foreign/repo"}
            parents = [{"sha": record.source_commit if case == "wrong_parent" else parent}]
            if case == "merge":
                parents.append({"sha": record.source_commit})
            response = {
                "ahead_by": 2 if case == "multiple" else 1,
                "behind_by": 0,
                "total_commits": 1,
                "status": "ahead",
                "base_commit": {"sha": parent, "commit": {"tree": {"sha": previous}}},
                "merge_base_commit": {"sha": parent},
                "commits": [{"author": {"login": "actions-user"}, "sha": head, "parents": parents, "commit": {"message": "Auto-fix: Format code with dprint", "tree": {"sha": "f" * 40 if case == "wrong_tree" else tree}}}],
                "files": [{"filename": FORMAT_PATH, "status": "modified"}],
            }
            return httpx.Response(200, request=httpx.Request(method, url), json=response)

        monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", compare)
        github.get_direct_successor_tree_strict.side_effect = GitHubClient(token="offline-fixture").get_direct_successor_tree_strict
    from auto_coder import development_pr_admission as fence

    monkeypatch.setattr(fence, "REPOSITORY", "owner/repo")
    admission = fence.DevelopmentPRAdmission(17, head)

    def current(repository, number):
        live = {"draft": False, **published, "html_url": admission.url, "head": {**published["head"], "sha": git(remote, "rev-parse", branch)}}
        fence.require_admitted_pr_read(repository, number, live)
        return live

    github.get_pull_request_metadata_strict.side_effect = current
    from auto_coder.pr_automation_guard import PRCommitHistory

    github.get_pr_automation_history_strict.side_effect = lambda *_: PRCommitHistory(git(remote, "rev-parse", branch), 0, ())
    github.get_authenticated_user_login.return_value = "controller"
    github.get_authenticated_controller_identity.return_value = None
    managed = SimpleNamespace(adoption=SimpleNamespace(adoption_id=record.adopted_specification_id))
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_pr", lambda *_args, **_kw: managed)
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_repair", lambda *_: managed)
    monkeypatch.setattr(local_job_handoff, "default_local_job_db_path", lambda: store.path)
    monkeypatch.setattr(cloud_pr_followup, "default_local_job_db_path", local_job_handoff.default_local_job_db_path)
    monkeypatch.setattr(pr_processor, "WorkflowPrBindingRepository", finalizer._binding_store)
    monkeypatch.setattr(
        IssueDispatchGuard,
        "inspect",
        lambda *_args, **_kw: SimpleNamespace(provider=OPENSANDBOX_PROVIDER, backend_name=record.backend_name, claim_incarnation=record.upstream_incarnation, provider_reference=record.job_id),
    )
    monkeypatch.setattr(pr_processor, "check_pr_repair_exhaustion", lambda *_args, **_kw: None)

    if case.startswith("conflict_"):
        _assert_conflict_refused_after_authority_drift(case, store, published, github, source, remote, monkeypatch, continuous)
        assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-1")
        return

    exported = []
    original_pack = opensandbox_issue._source_pack

    def export_then_change(*args, **kwargs):
        size = original_pack(*args, **kwargs)
        exported.append(size)
        if case == "later_wrong_role" and receipts:
            monkeypatch.setattr(IssueDispatchGuard, "inspect", lambda *_args, **_kw: None)
        elif case == "later_revoked" and receipts:
            monkeypatch.setattr(ManagedImplementationContracts, "resolve_repair", MagicMock(side_effect=ValueError("Adoption revoked")))
        elif case.endswith("_head"):
            github.get_pull_request_metadata_strict.side_effect = lambda *_: {**published, "head": {**published["head"], "sha": "a" * 40}}
        elif case.endswith("_base"):
            published["base"]["sha"] = "a" * 40
        elif case.endswith("_route"):
            monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(tmp_path / "other.sock"))
        elif case.endswith("_adoption"):

            def revoked(*_):
                raise RuntimeError("adopted contract revoked")

            monkeypatch.setattr(ManagedImplementationContracts, "resolve_repair", revoked)
        elif case == "ci_export_closed":
            published["state"] = "closed"
        elif case == "ci_export_owner":
            monkeypatch.setattr(IssueDispatchGuard, "inspect", lambda *_args, **_kw: None)
        elif case.endswith("_draft"):
            published["draft"] = True
        elif case == "review_export_discussion":
            github.get_pr_review_threads_strict.return_value = [replace(discussion, is_resolved=True)]
        return size

    if "_export_" in case or case.startswith("later_"):
        monkeypatch.setattr(opensandbox_issue, "_source_pack", export_then_change)
    receipts = []
    lost_responses = []

    def record_receipt(_broker, receipt):
        assert git(remote, "rev-parse", branch) == receipt.resulting_head
        assert receipt.admitted_head == head
        if advanced:
            with pytest.raises(BrokerError, match="accepted repair lease" if lost_responses or (case == "lost_receipt" and receipts) else "contradicts"):
                journal.record_repair_publication(replace(receipt, admitted_head=bindings[0].head))
        journal.record_repair_publication(receipt)
        LeaseJournal(journal.path, "scope", resources).record_repair_publication(receipt)
        with pytest.raises(BrokerError):
            journal.record_repair_publication(replace(receipt, job="0" * 64))
        with pytest.raises(BrokerError):
            journal.record_repair_publication(replace(receipt, resulting_head="0" * 40))
        if case == "second_review_lost" and len(receipts) == 1 and not lost_responses:
            lost_responses.append(receipt)
            raise OSError("lost review receipt")
        receipts.append(receipt)

    def accept_repair(request, binding):
        if continuous:
            from auto_coder.opensandbox_session_binding import Admission, admission_digest

            admitted_job = store.get(request["job_id"])
            assert admitted_job.opensandbox_route == record.opensandbox_route != ""
            assignment = Admission(**request["admission"])
            assert admission_digest(request) == request["admission_digest"]
            assert assignment.adoption == record.adopted_specification_id
            assert assignment.kind == admitted_job.kind.value
            if case == "success":
                assert "untrusted evidence" in request["prompt"] and head in request["prompt"]
            assert assignment.upstream_incarnation == admitted_job.upstream_incarnation
        waiting = journal.claim(replace(initial_request, job_id=request["job_id"], incarnation=request["execution_incarnation"], repair=RepairSource(binding, request["source_commit"], request.get("successor_tree", ""))), 180)
        active, _token = journal.attach_repair(waiting, binding, journal.available_session(binding), resources)
        journal.begin_resume(active, resources)
        journal.confirm_reactivation(active)
        prior = journal.consume_session(binding, active)
        if case != "unknown_execution":
            journal.complete_repair(binding, Evidence(prior.sandbox, prior.thread, "turn-2"), active)
            premature = RepairPublication(binding.repository, binding.pr, binding.ref, request["job_id"], request["execution_incarnation"], binding.head, "f" * 40)
            with pytest.raises(BrokerError, match="accepted repair lease"):
                journal.record_repair_publication(premature)
            journal.authorize_retention(active, "repair-ack")
            journal.retire_paused(active, resources, expected="retain-authorized")
        return prior

    monkeypatch.setattr(_Broker, "record_repair_publication", record_receipt)
    real_worker_execute = _Broker.execute

    discussion = None

    def run_review(*, next_review=False):
        nonlocal discussion
        from auto_coder.invocation_admission import InvocationAdmissionGate
        from auto_coder.local_job_runner import LocalJobRunner
        from auto_coder.pr_correction_job import PRCorrectionJobAdapter, build_captured_executor
        from auto_coder.util.gh_cache import PullRequestRoutingMetadata, ReviewThread, ReviewThreadComment

        if case in {"review_no_edit", "review_to_review"} and not next_review:
            managed.render = lambda: "REQ-004: Exercise the real editor interaction path."
            finding = "Add the mandatory production-bundle test for REQ-004."
        else:
            managed.render = lambda: "Fixture adopted counter contract"
            finding = "Add the missing later.txt value 3." if next_review or case.startswith("second_review") else "Correct counter.txt to 2."
        review_id = "distinct-review-thread" if next_review else "review-thread"
        discussion = ReviewThread(id=review_id, comments=[ReviewThreadComment(database_id=102 if next_review else 101, body=finding, author_login="reviewer", author_id=52)])
        github.get_pr_review_threads_strict.return_value = [discussion]
        github.get_pull_request_routing_metadata_strict.return_value = PullRequestRoutingMetadata("https://api.github.com", "owner/repo", 17, "open", published["body"], "owner/repo", branch, head, "alice")
        monkeypatch.setattr(pr_processor, "controller_author_set_for_client", lambda *_: "controller")
        monkeypatch.chdir(source)
        if case == "review_hook_rewrite":
            hook = source / ".git/hooks/pre-commit"
            hook.write_text("#!/bin/sh\necho rewritten > counter.txt\ngit add counter.txt\n")
            hook.chmod(0o700)

        review_calls = []
        wire_case = case if case in REVIEW_REPLIES or case in REVIEW_WIRE_FAILURES or case in LOST_RETENTION_RECEIPTS | {"review_wire_changed", "review_unrun_acceptance", "review_same_summary_with_edit", "review_refusal_with_edits"} else ""
        if case == "review_to_review":
            wire_case = "review_wire_changed" if next_review else "review_lost_retention_receipt"
        worker_execute = real_worker_execute

        def review_execute(_self, request, workspace, identity, pack, _seconds, *, on_started):
            review_calls.append(request)
            assert git(workspace, "rev-parse", "HEAD") == head == identity["source_commit"]
            if wire_case:
                return _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, bindings[0], lease, resources, wire_case=wire_case, worker_execute=worker_execute)
            if advanced:
                _, result = _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, bindings[0], lease, resources, refusal=case == "review_refusal")
                return result
            assert pack.read(4) == b"PACK"
            assert accept_repair(request, SessionPublication.parse(request["repair"])).thread == "thread-1"
            if case == "review_refusal":
                return OpenSandboxResult("CANNOT_FIX", durable_session=True)
            (workspace / "counter.txt").write_text("2\n")
            return OpenSandboxResult("ACTION_SUMMARY: Repaired counter", durable_session=True)

        monkeypatch.setattr(_Broker, "execute", review_execute)
        outcome = pr_processor._delegate_cloud_review_thread_repair("owner/repo", published, github_client=github, unresolved_threads=(discussion,), config=AutomationConfig())
        jobs = [job for job in store.discover_unsettled() if job.kind is LocalJobKind.PR_REVIEW_CORRECTION]
        assert len(jobs) == 1, list(outcome)
        adapter = PRCorrectionJobAdapter(github, build_captured_executor, store)
        runner = LocalJobRunner(store, InvocationAdmissionGate(), repository="owner/repo", capacity=1, adapters={LocalJobKind.PR_REVIEW_CORRECTION: adapter})
        trace = get_trace_collector()
        with trace.start_execution("owner/repo", "pr", 17, origin="local-backend") if wire_case else nullcontext():
            try:
                assert runner.poll() == 1
            finally:
                runner.close(wait=True)
        if wire_case:
            from auto_coder.opensandbox_ci_repair import repair_history
            from auto_coder.pr_correction_job import resume_pr_correction_publication, verified_correction_artifact

            finished = store.get(jobs[0].job_id)
            artifact = verified_correction_artifact(store, finished, finished.invocation_outcome)
            request = adapter._request(finished)
            retained = LocalReviewRepairStore(local_review_repair_db_path("owner/repo")).get(request)
            with sqlite3.connect(journal.path) as db:
                label, disposition = db.execute("SELECT label,disposition FROM leases WHERE job=?", (finished.job_id,)).fetchone()
            terminal = json.loads((tmp_path / f"{label}.jsonl").read_text().splitlines()[-1])
            result = json.loads(artifact.output)
            assert len(review_calls) == 1
            events = trace.get_snapshot(repository="owner/repo", item_type="pr", item_number=17).events
            (invocation,) = [event for event in events if event.stage_id == "llm.local-execution" and event.outcome and event.facts["invocation_id"] == finished.execution_incarnation]
            assert invocation.facts["invocation_mode"] == "continuation"
            if wire_case in REVIEW_WIRE_FAILURES:
                assert invocation.outcome == "failed"
                assert finished.invocation_outcome is InvocationOutcome.FAILED
                assert result["phase"] == retained.phase == "indeterminate"
                diagnostic = {
                    "review_missing_receipt": "disconnected before returning a result",
                    "review_missing_confirmation": "did not confirm accepted repair retention",
                }.get(wire_case, "OpenSandbox broker reported a failed job")
                assert diagnostic in finished.diagnostic
                assert "non-root" not in finished.diagnostic
                assert not result.get("terminal_response")
                assert (terminal["outcome"], terminal["stage"], disposition) == ("failed", REVIEW_WIRE_FAILURES[wire_case], "retained")
                assert not receipts and git(remote, "rev-parse", branch) == head
                if wire_case == "review_missing_confirmation":
                    from auto_coder.cloud_issue_followup import CloudFollowup
                    from auto_coder.opensandbox_ci_repair import followup_coordinates

                    reopened = local_job_handoff.LocalJobStore(store.path)
                    assert reopened.settle(local_job_handoff.LocalJobClaim(finished, True), "PR validation wake scheduled")
                    with pytest.raises(opensandbox_issue.OpenSandboxIssueError, match="latest verified settled turn"):
                        followup_coordinates(reopened, reopened.get(finished.job_id))
                    config = AutomationConfig()
                    config.cloud_followup = CloudFollowup(finished.job_id, "Check a distinct CI failure.")
                    with fence.development_pr_scope(admission):
                        blocked = pr_processor.admit_pr_followup("owner/repo", 17, github, config, pr_processor.LocalPRRepairContext(reopened, "lost-confirmation"))
                    assert blocked.disposition is RepairDisposition.DEFERRED
                    assert "latest verified settled turn" in blocked.reason
                    assert not reopened.discover_unsettled()
                    with pytest.raises(BrokerError, match="consumed"):
                        LeaseJournal(journal.path, "scope", resources).available_session(bindings[0])
                return
            assert invocation.outcome == "completed"
            assert disposition == "accepted-retained"
            assert resume_pr_correction_publication(finished, store, github_client=github) == result["phase"]
            assert store.settle(local_job_handoff.LocalJobClaim(finished, True), "PR validation wake scheduled")
            finished = store.get(finished.job_id)
            if wire_case in REVIEW_REPLIES or wire_case in {"review_unrun_acceptance", "review_refusal_with_edits", "review_lost_retention_receipt"}:
                assert finished.state is LocalJobState.SETTLED
                if wire_case in {"review_empty_refusal", "review_refusal_with_edits"}:
                    assert finished.invocation_outcome is InvocationOutcome.CANNOT_FIX
                    assert result["phase"] == retained.phase == "terminal_failure"
                else:
                    assert finished.invocation_outcome is InvocationOutcome.COMPLETED, finished.diagnostic
                    assert result["phase"] == retained.phase == "completed_no_change"
                    assert retained.result_sha == head
                    (same_head,) = repair_history(store, finished, bindings[0], include_current=True)
                    assert (same_head.job, same_head.admitted_head, same_head.resulting_head) == (finished.job_id, head, head)
                    resumed = LeaseJournal(journal.path, "scope", resources)
                    assert resumed.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-2", ("turn-1",))
                    _verify_wire_review(tmp_path, finished, request, discussion, source, head, unchanged=True)
                expected_reply = "CANNOT_FIX" if wire_case == "review_refusal_with_edits" else REVIEW_REPLIES.get(wire_case, REVIEW_REPLIES["review_no_edit"])
                assert result["terminal_response"] == expected_reply
                assert not receipts and git(remote, "rev-parse", branch) == head
                return finished
            assert result["terminal_response"] == (REVIEW_REPLIES["review_no_edit"] if wire_case == "review_same_summary_with_edit" else "ACTION_SUMMARY: Repaired counter")
            _verify_wire_review(tmp_path, finished, request, discussion, source, git(remote, "rev-parse", branch), unchanged=False)
        if "_export_" in case:
            assert review_calls == []
            assert len(exported) == 1 and exported[0] > 0
            assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-1")
            assert git(remote, "rev-parse", branch) == head and not receipts
            return
        if case == "review_hook_rewrite":
            assert git(remote, "rev-parse", branch) == head
            assert not receipts
            failed = store.get(jobs[0].job_id)
            assert failed.invocation_outcome is InvocationOutcome.FAILED
            assert "differs from the staged tree" in failed.diagnostic
            return
        if case == "review_refusal":
            finished = store.get(jobs[0].job_id)
            assert finished.invocation_outcome is InvocationOutcome.CANNOT_FIX
            assert len(review_calls) == 1 and not receipts
            assert git(remote, "rev-parse", branch) == head
            assert git(remote, "show", f"{branch}:counter.txt") == "1"
            return
        assert git(remote, "rev-parse", f"{branch}^") == head, store.get(jobs[0].job_id)
        if next_review:
            assert git(remote, "show", f"{branch}:later.txt") == "3"
        else:
            assert git(remote, "show", f"{branch}:counter.txt") == "2"
        if case == "second_review_lost":
            from auto_coder.pr_correction_job import resume_pr_correction_publication

            pending = store.get(jobs[0].job_id)
            assert pending.invocation_outcome is InvocationOutcome.FAILED
            assert resume_pr_correction_publication(pending, store, github_client=github) == "awaiting_validation"
            assert lost_responses == [receipts[1]]
        assert len(receipts) == (2 if case.startswith("second_review") else 1)
        return store.get(jobs[0].job_id)

    if case.startswith("review"):
        reviewed = run_review()
        if case == "review_to_review":
            from auto_coder.pr_correction_job import PRCorrectionJobAdapter

            # A later authoritative head permits the ordinary verifier to
            # adjudicate A. Same-head review remains fenced in run_review.
            parent = head
            previous = git(source, "rev-parse", "HEAD^{tree}")
            (source / FORMAT_PATH).write_text(FORMATTED + "\n")
            git(source, "-c", "user.name=actions-user", "commit", "-a", "-m", "Auto-fix: Format code with dprint")
            git(source, "push", "origin", f"HEAD:refs/heads/{branch}")
            head = git(remote, "rev-parse", branch)
            tree = git(remote, "rev-parse", f"{head}^{{tree}}")
            published["head"]["sha"] = head
            _verify_wire_review(tmp_path, reviewed, PRCorrectionJobAdapter._request(reviewed), discussion, source, head, unchanged=False)
            store = local_job_handoff.LocalJobStore(store.path)
            journal = LeaseJournal(journal.path, "scope", resources)
            later = run_review(next_review=True)
            assert later.source_commit == head and later.job_id != reviewed.job_id
            assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-3", ("turn-1", "turn-2"))
            return
        if case != "review_no_edit":
            return
        from auto_coder.cloud_issue_followup import CloudFollowup

        store = local_job_handoff.LocalJobStore(store.path)
        journal = LeaseJournal(journal.path, "scope", resources)
        assert store.get(reviewed.job_id) == reviewed
        duplicate = pr_processor._delegate_cloud_review_thread_repair("owner/repo", published, github_client=github, unresolved_threads=(discussion,), config=AutomationConfig())
        assert duplicate.local_phase == "awaiting_validation"
        separate_review = replace(discussion, id="new-review-thread", comments=[replace(discussion.comments[0], database_id=102, body="Correct a separate editor boundary.")])
        github.get_pr_review_threads_strict.return_value = [discussion, separate_review]
        pending_review = pr_processor._delegate_cloud_review_thread_repair("owner/repo", published, github_client=github, unresolved_threads=(separate_review,), config=AutomationConfig())
        assert pending_review.local_phase == "awaiting_validation"
        assert not store.discover_unsettled()

        config = AutomationConfig()
        config.cloud_followup = CloudFollowup(reviewed.job_id, "Repair the independently selected later.txt CI failure.")
        authority = CIRepairAuthority(True, "fresh exact-head CI failure", head, snapshot(head))
        monkeypatch.setattr(pr_processor, "current_ci_failure_authority", lambda *_a, **_kw: nullcontext(authority))
        monkeypatch.setattr("auto_coder.ci_repair_authority.current_ci_failure_authority", lambda *_a, **_kw: nullcontext(authority))
        monkeypatch.setattr(pr_processor, "get_detailed_checks_from_history", lambda *_a, **_kw: SimpleNamespace(failed_checks=()))
        context = pr_processor.LocalPRRepairContext(store, "distinct-ci-job")
        with fence.development_pr_scope(admission):
            offered = pr_processor.admit_pr_followup("owner/repo", 17, github, config, context)
        assert offered.receipt, offered.reason
        assert offered.receipt != reviewed.job_id
        worker_execute = real_worker_execute

        def execute_followup(_self, request, workspace, identity, pack, _seconds, *, on_started):
            assert request["repair_followup_job"] == reviewed.job_id
            assert request["source_commit"] == head
            assert [row["job"] for row in request["repair_history"]] == [reviewed.job_id]
            return _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, bindings[0], lease, resources, wire_case="ci_wire_changed", worker_execute=worker_execute)

        monkeypatch.setattr(_Broker, "execute", execute_followup)
        adapter = build_pr_local_job_adapters(github, config, store, repository_path=source)[LocalJobKind.PR_CI_FAILURE]
        runner = Harness(tmp_path, source, remote, head, record.source_commit, store, github).runner(adapter)
        try:
            assert runner.poll() == 1
        finally:
            runner.close(wait=True)
        later = store.get(offered.receipt)
        assert later.invocation_outcome is InvocationOutcome.COMPLETED, later.diagnostic
        wakes = []
        with fence.development_pr_scope(admission):
            repaired = build_pr_repair_finalizer(github, store, lambda *args: wakes.append(args) or True).finalize(later.job_id)
        assert repaired.disposition is PRRepairPublicationDisposition.PUBLISHED, repaired.diagnostic
        new_head = git(remote, "rev-parse", branch)
        assert wakes == [("owner/repo", 17, new_head)]
        assert git(remote, "rev-parse", f"{branch}^") == head
        assert git(remote, "show", f"{branch}:later.txt") == "3"
        assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-3", ("turn-1", "turn-2"))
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

    def execute(_self, request, workspace, identity, pack, _seconds, *, on_started):
        broker_entries.append(tuple(active))
        if advanced:
            if case in {"ci_wire_no_change", "ci_lost_retention_receipt", "ci_missing_confirmation"}:
                return _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, bindings[0], lease, resources, wire_case=case, worker_execute=real_worker_execute)
            no_change = case in {"operator_followup", "operator_repeat"} and len(broker_calls) == 1
            if case == "operator_followup" and len(broker_calls) == 2:
                assert "The second failure is in the later.txt check." in request["prompt"]
            if case == "operator_repeat" and len(broker_calls) == 2:
                assert "Use the current diagnostic to update later.txt." in request["prompt"]
            refusal = case == "ci_refusal" or (case == "operator_repeat" and no_change)
            prior, result = _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, bindings[0], lease, resources, no_change=no_change, refusal=refusal)
            broker_calls.append(prior)
            return result
        assert pack.read(4) == b"PACK"
        assert request["durable_session"] is True and request["source_commit"] == identity["source_commit"] == head
        assert git(workspace, "rev-parse", "HEAD") == head and workspace != source
        binding = SessionPublication.parse(request["repair"])
        assert binding == bindings[0]
        broker_calls.append(accept_repair(request, binding))
        if case == "unknown_execution":
            raise BrokerError("synthetic lost response")
        if case == "ci_refusal":
            (workspace / "counter.txt").write_text("partial\n")
            return OpenSandboxResult("CANNOT_FIX", durable_session=True)
        (workspace / "counter.txt").write_text("2\n")
        return OpenSandboxResult("ACTION_SUMMARY: Repaired counter", durable_session=True)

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
    if case == "ci_refusal":
        assert completed.invocation_outcome is InvocationOutcome.CANNOT_FIX
        assert json.loads(store.get_result_artifact(completed.result_reference).output)["observed_output"] == "CANNOT_FIX"
        assert broker_calls == [Evidence("sandbox-1", "thread-1", "turn-1")] and not receipts
        assert git(remote, "show", f"{branch}:counter.txt") == "1"
        return
    if case == "ci_missing_confirmation":
        assert completed.invocation_outcome is InvocationOutcome.FAILED
        assert "did not confirm accepted repair retention" in store.get_result_artifact(completed.result_reference).output
        with pytest.raises(BrokerError, match="consumed"):
            LeaseJournal(journal.path, "scope", resources).available_session(bindings[0])
        return
    if case in {"ci_wire_no_change", "ci_lost_retention_receipt"}:
        assert completed.invocation_outcome is InvocationOutcome.NO_CHANGE
        artifact = json.loads(store.get_result_artifact(completed.result_reference).output)
        assert artifact["observed_output"] == "NO_CHANGE" and artifact["changed_files"] == []
        assert build_pr_repair_finalizer(github, store, lambda *_: pytest.fail("unexpected CI wake")).finalize(completed.job_id).disposition is PRRepairPublicationDisposition.NO_CHANGE
        assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-2", ("turn-1",))
        if case == "ci_wire_no_change":
            from auto_coder.cloud_issue_followup import CloudFollowup

            store = local_job_handoff.LocalJobStore(store.path)
            config = AutomationConfig()
            config.cloud_followup = CloudFollowup(completed.job_id, "Inspect the newly observed CI failure.")
            monkeypatch.setattr(pr_processor, "current_ci_failure_authority", current_ci)
            monkeypatch.setattr(pr_processor, "get_detailed_checks_from_history", lambda *_a, **_kw: SimpleNamespace(failed_checks=()))
            context = pr_processor.LocalPRRepairContext(store, "fresh-ci")
            with fence.development_pr_scope(admission):
                blocked = pr_processor.admit_pr_followup("owner/repo", 17, github, config, context)
            assert blocked.disposition is RepairDisposition.DEFERRED
            assert "Previously consumed CI evidence" in blocked.reason
            assert not store.discover_unsettled()
            fact = authority.snapshot.facts[0]
            fresh = replace(authority.snapshot, facts=(replace(fact, execution=replace(fact.execution, attempt=fact.execution.attempt + 1)),))
            authority = replace(authority, snapshot=fresh)
            with fence.development_pr_scope(admission):
                offered = pr_processor.admit_pr_followup("owner/repo", 17, github, config, context)
            assert offered.receipt, offered.reason
            assert store.get_pr_repair_claim(offered.receipt).failed_check_identities == authority.failure_identities
            after_export = authority
            adapter = build_pr_local_job_adapters(github, config, store, repository_path=source)[LocalJobKind.PR_CI_FAILURE]
            runner = Harness(tmp_path, source, remote, head, record.source_commit, store, github).runner(adapter)
            try:
                assert runner.poll() == 1
            finally:
                runner.close(wait=True)
            next_ci = store.get(offered.receipt)
            assert next_ci.invocation_outcome is InvocationOutcome.NO_CHANGE, next_ci.diagnostic
            assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-3", ("turn-1", "turn-2"))
        return
    chain_case = case in {"second", "operator_followup", "operator_repeat", "later_revoked", "later_wrong_role", "second_review", "second_review_lost", "second_formatter", "reused_ci", "stale_ci", "lost_receipt", "corrupt_result"}
    if not chain_case and case not in ("success", "formatter", "stale_result"):
        assert completed.invocation_outcome is not InvocationOutcome.COMPLETED
        if "_export_" in case:
            assert len(exported) == 1 and exported[0] > 0
            assert completed.invocation_outcome is InvocationOutcome.FAILED
            assert completed.provider_entered and not broker_entries and not broker_calls and not receipts
            if case in {"ci_export_healed", "ci_export_generation"}:
                assert reads == [False, True]
            assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-1")
        elif case != "unknown_execution":
            assert broker_calls == []
            assert journal.available_session(bindings[0]) == Evidence("sandbox-1", "thread-1", "turn-1")
            assert completed.provider_entered == (case == "wrong_tree")
        else:
            assert broker_calls == [Evidence("sandbox-1", "thread-1", "turn-1")]
            with pytest.raises(BrokerError, match="consumed"):
                journal.available_session(bindings[0])
        return
    assert broker_calls == [Evidence("sandbox-1", "thread-1", "turn-1")]
    assert broker_entries == [(2,)] and not active
    assert completed.state is LocalJobState.DOWNSTREAM_EFFECTS_PENDING and completed.invocation_outcome is InvocationOutcome.COMPLETED
    assert Path(completed.workspace_path, "counter.txt").read_text() == "2\n"
    wakes = []
    repair_finalizer = build_pr_repair_finalizer(github, store, lambda *args: wakes.append(args) or True)
    if case == "stale_result":
        git(source, "commit", "--allow-empty", "-m", "concurrent advancement")
        git(source, "push", "origin", f"HEAD:refs/heads/{branch}")
        assert repair_finalizer.finalize(completed.job_id).disposition is PRRepairPublicationDisposition.PENDING
        assert git(remote, "rev-parse", branch) == git(source, "rev-parse", "HEAD")
        assert receipts == wakes == []
        return
    with fence.development_pr_scope(admission):
        repaired = repair_finalizer.finalize(completed.job_id)
        assert repaired.disposition is PRRepairPublicationDisposition.PUBLISHED, repaired.diagnostic
        with pytest.raises(fence.DevelopmentAdmissionRefused):
            current("owner/repo", 17)
    assert git(remote, "rev-parse", branch) == repaired.candidate_sha
    assert git(remote, "rev-parse", f"{branch}^") == head
    assert git(remote, "show", f"{branch}:counter.txt") == "2"
    assert wakes == [("owner/repo", 17, repaired.candidate_sha)]
    assert len(receipts) == 1 and receipts[0].resulting_head == repaired.candidate_sha
    assert len(creates) == 1
    if advanced:
        assert git(remote, "show", f"{branch}:{FORMAT_PATH}") == FORMATTED.strip()
        assert git(remote, "rev-parse", f"{branch}^^") == bindings[0].head
        assert store.get_effect(record.job_id, record.execution_incarnation, "opensandbox_session").evidence == f"17:{bindings[0].head}"
        assert github.get_direct_successor_tree_strict.call_count == 1
        proof = dict(repository="owner/repo", pr=17, publication_attempt=record.job_id, head=repaired.candidate_sha, merge="e" * 40)
        for stale in (head, bindings[0].head):
            with pytest.raises(BrokerError, match="accepted lease"):
                journal.authorize_merge_cleanup({**proof, "head": stale})
        if chain_case:
            original = _legacy_first_repair(journal.path)
            journal = LeaseJournal(journal.path, "scope", resources)
            assert journal.available_session(bindings[0]) == Evidence(lease.sandbox_id, "thread-1", "turn-2", ("turn-1",))
            assert store.get(completed.job_id).state is LocalJobState.SETTLED
            previous_head = head
            parent = repaired.candidate_sha
            head = parent
            if case == "second_formatter":
                git(source, "fetch", "origin", branch)
                git(source, "switch", "--detach", "FETCH_HEAD")
                (source / FORMAT_PATH).write_text(FORMATTED + "\n")
                git(source, "commit", "-a", "-m", "Format new correction")
                git(source, "push", "origin", f"HEAD:refs/heads/{branch}")
                head = git(remote, "rev-parse", branch)
                tree = git(remote, "rev-parse", f"{head}^{{tree}}")
                previous = git(remote, "rev-parse", f"{parent}^{{tree}}")
            published["head"]["sha"] = head
            admission = fence.DevelopmentPRAdmission(17, head)
            if case.startswith("second_review"):
                from auto_coder.opensandbox_ci_repair import followup_coordinates, repair_history

                review = run_review()
                assert store.settle(local_job_handoff.LocalJobClaim(review, True), "PR validation wake scheduled")
                assert git(remote, "rev-parse", f"{branch}^^") == previous_head
                assert git(remote, "show", f"{branch}:later.txt") == "3"
                assert journal.available_session(bindings[0]).history == ("turn-1", "turn-2", "turn-3")
                assert repair_history(store, replace(review, job_id="0" * 64), bindings[0]) == tuple(receipts)
                assert followup_coordinates(store, store.get(review.job_id)) == ("owner/repo", branch, receipts[1].resulting_head, "owner/repo", "main", record.source_commit)
                journal.authorize_merge_cleanup({**proof, "head": receipts[1].resulting_head})
                assert journal.merge_cleanup() == (lease.sandbox_id, lease.label, "pending")
                return
            exported.clear()
            fresh = snapshot(previous_head if case == "stale_ci" else head)
            if case != "reused_ci":
                fact = fresh.facts[0]
                fresh = replace(fresh, facts=(replace(fact, execution=replace(fact.execution, run_id="303")),))
            authority = CIRepairAuthority(True, "current exact-head CI failure", head, fresh)
            if case == "operator_repeat":
                from auto_coder.local_pr_repair_job import local_pr_repair_evidence_identity

                evidence_id = local_pr_repair_evidence_identity(completed.adopted_specification_id, head, record.source_commit, RepairKind.CI_FAILURE, authority.failure_identities)

                def ordinary_replay(empty_turn):
                    assert empty_turn.upstream_incarnation == evidence_id and empty_turn.upstream_attempt != evidence_id
                    with pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(store, "ordinary-replay")):
                        replay = pr_processor._offer_selected_local_pr_repair("owner/repo", published, RepairKind.CI_FAILURE, github, ci_authority=authority)
                    assert replay.local_handoff is None and f"{empty_turn.job_id} already settled" in replay.reason
                    assert store.pr_repair_for_attempt("owner/repo", 17, LocalJobKind.PR_CI_FAILURE, evidence_id) is None
                    assert git(remote, "rev-parse", branch) == head and len(receipts) == 1

                _operator_cli(monkeypatch, tmp_path, source, github, store, slots, store.get(completed.job_id), published, current_ci, broker_calls, ordinary_replay=ordinary_replay)
                assert [entry.history for entry in broker_calls] == [("turn-1",), ("turn-1", "turn-2"), ("turn-1", "turn-2", "turn-3")]
                assert journal.available_session(bindings[0]) == Evidence(lease.sandbox_id, "thread-1", "turn-4", ("turn-1", "turn-2", "turn-3"))
                assert len(receipts) == 2 and git(remote, "rev-parse", f"{branch}^") == head
                assert git(remote, "show", f"{branch}:later.txt") == "3" and creates == [17]
                return
            if case == "corrupt_result":
                with sqlite3.connect(store.path) as db:
                    db.execute("UPDATE local_job_effects SET evidence='{}' WHERE job_id=? AND name='push'", (completed.job_id,))
            with pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(store, "later-repair")):
                offered = pr_processor._offer_selected_local_pr_repair(
                    "owner/repo",
                    published,
                    RepairKind.CI_FAILURE,
                    github,
                    ci_authority=authority,
                    repair_store=LocalReviewRepairStore(tmp_path / "reviews.sqlite"),
                    store=store,
                    failed_checks=({"name": "fixture-test", "id": 303},),
                )
            assert offered.receipt and offered.receipt != completed.job_id, offered.reason
            trace = get_trace_collector()
            trace.clear()
            with trace.start_execution("owner/repo", "pr", 17, origin="local-backend"):
                runner = harness.runner(adapter)
                try:
                    assert runner.poll() == 1
                finally:
                    runner.close(wait=True)
            later = store.get(offered.receipt)
            assert later.execution_incarnation != completed.execution_incarnation
            events = trace.get_snapshot(repository="owner/repo", item_type="pr", item_number=17).events
            results = [event for event in events if event.stage_id == "llm.local-execution" and event.outcome]
            if case == "second":
                from tests.test_dashboard_observability import _mounted_detail

                assert [(event.outcome, event.facts["invocation_mode"], event.facts["invocation_id"]) for event in results] == [("completed", "continuation", later.execution_incarnation)]
                with patch("auto_coder.dashboard.ui") as ui:
                    assert f"Local LLM call: {OPENSANDBOX_PROVIDER}" in _mounted_detail(ui, "pr", 17, "owner/repo")
            trace.clear()
            if case == "operator_followup":
                assert repair_finalizer.finalize(later.job_id).disposition is PRRepairPublicationDisposition.CANNOT_FIX
                later = store.get(later.job_id)
                assert later.state is LocalJobState.SETTLED and later.invocation_outcome is InvocationOutcome.CANNOT_FIX
                assert git(remote, "rev-parse", branch) == head and len(wakes) == len(receipts) == 1
                assert [entry.history for entry in broker_calls] == [("turn-1",), ("turn-1", "turn-2")]
                with pr_processor.local_pr_repair_context(pr_processor.LocalPRRepairContext(store, "ordinary-replay")):
                    replay = pr_processor._offer_selected_local_pr_repair("owner/repo", published, RepairKind.CI_FAILURE, github, ci_authority=authority)
                assert replay.local_handoff is None and f"{later.job_id} already settled" in replay.reason
                assert not store.unsettled_pr_repair("owner/repo", 17)
                _operator_cli(monkeypatch, tmp_path, source, github, store, slots, later, published, current_ci, broker_calls)
                assert broker_calls[-1] == Evidence(lease.sandbox_id, "thread-1", "turn-3", ("turn-1", "turn-2"))
                assert len(broker_calls) == 3 and len(receipts) == 2
                assert journal.available_session(bindings[0]).history == ("turn-1", "turn-2", "turn-3", "turn-4")
                assert git(remote, "rev-parse", f"{branch}^") == head
                assert git(remote, "show", f"{branch}:later.txt") == "3"
                assert creates == [17]
                return
            if case.startswith("later_"):
                assert later.provider_entered and later.invocation_outcome is InvocationOutcome.FAILED
                assert [event.outcome for event in results] == ["failed"]
                assert len(broker_calls) == len(receipts) == 1 and git(remote, "rev-parse", branch) == head
                assert journal.available_session(bindings[0]).turn == "turn-2"
                return
            if case in ("stale_ci", "reused_ci", "corrupt_result"):
                assert results == []
                assert not later.provider_entered and later.invocation_outcome is not InvocationOutcome.COMPLETED
                assert len(broker_calls) == len(receipts) == 1 and git(remote, "rev-parse", branch) == head
                assert journal.available_session(bindings[0]).turn == "turn-2"
                return
            assert later.invocation_outcome is InvocationOutcome.COMPLETED, later.diagnostic
            assert broker_calls[1] == Evidence(lease.sandbox_id, "thread-1", "turn-2", ("turn-1",))
            assert len(broker_calls) == 2 and len(receipts) == 1
            with pytest.raises(BrokerError, match="consumed"):
                journal.authorize_merge_cleanup(proof)
            with fence.development_pr_scope(admission):
                if case == "lost_receipt":

                    def lost(_broker, receipt):
                        journal.record_repair_publication(receipt)
                        raise OSError("lost response")

                    monkeypatch.setattr(_Broker, "record_repair_publication", lost)
                    pending = repair_finalizer.finalize(later.job_id)
                    assert pending.disposition is PRRepairPublicationDisposition.PENDING
                    assert len(wakes) == 1 and git(remote, "rev-parse", branch) == pending.candidate_sha
                    monkeypatch.setattr(_Broker, "record_repair_publication", record_receipt)
                    monkeypatch.setattr("auto_coder.pr_repair_finalizer.git_push", lambda **_kwargs: pytest.fail("second push after lost broker receipt"))
                    repair_finalizer = build_pr_repair_finalizer(github, store, lambda *args: wakes.append(args) or True)
                final = repair_finalizer.finalize(later.job_id)
                assert final.disposition is PRRepairPublicationDisposition.PUBLISHED, final.diagnostic
            assert store.get(later.job_id).state is LocalJobState.SETTLED
            assert git(remote, "rev-parse", branch) == final.candidate_sha
            assert git(remote, "rev-parse", f"{branch}^") == head
            assert git(remote, "show", f"{branch}:later.txt") == "3"
            assert [r.admitted_head for r in receipts] == [previous_head, head]
            assert [r.resulting_head for r in receipts] == [parent, final.candidate_sha]
            assert wakes == [("owner/repo", 17, parent), ("owner/repo", 17, final.candidate_sha)]
            journal = LeaseJournal(journal.path, "scope", resources)
            assert journal.available_session(bindings[0]).history == ("turn-1", "turn-2", "turn-3")
            with sqlite3.connect(journal.path) as db:
                assert db.execute("SELECT publication,thread,turn,repair_turn,repair_sandbox,repair_lease,repair_publication FROM codex_session").fetchone() == original
                assert db.execute("SELECT generation,native_turn,repair_head,publication_receipt FROM leases WHERE generation>0 ORDER BY generation").fetchall() == [(1, "turn-2", previous_head, original[-1]), (2, "turn-3", head, json.dumps(vars(receipts[1]), sort_keys=True))]
            with pytest.raises(BrokerError):
                journal.record_repair_publication(receipts[0])
            with pytest.raises(BrokerError, match="accepted lease"):
                journal.authorize_merge_cleanup(proof)
            proof["head"] = final.candidate_sha
        journal.authorize_merge_cleanup(proof)
        assert journal.merge_cleanup() == ("sandbox-1", lease.label, "pending")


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
    assert adapter.authorize_provider_entry(job)
    assert job.job_id in adapter._executors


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


def test_missing_review_publication_cannot_restart_an_editor(tmp_path, monkeypatch):
    from auto_coder import local_review_repair as review

    monkeypatch.setattr(review, "_prepare_default_executor", lambda *_: pytest.fail("fallback editor"))
    request = review.LocalReviewRepairRequest("owner/repo", 17, "owner/repo", "issue-41-attempt-0", "a" * 40, ("finding",), "retained")
    outcome = review.execute_local_review_repair(request, store=LocalReviewRepairStore(tmp_path / "empty.sqlite"), local_job_id="job", opensandbox_session=True)
    assert outcome == review.LocalReviewRepairOutcome("publication_pending", "Exact OpenSandbox candidate unavailable")
