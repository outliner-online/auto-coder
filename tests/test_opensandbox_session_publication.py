"""Exact ordinary Issue publication and CI repair with a synthetic broker boundary."""

import json
import sqlite3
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
from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER, OpenSandboxResult, _Broker
from auto_coder.opensandbox_native_session import Evidence
from auto_coder.opensandbox_session_binding import RepairPublication, RepairSource, SessionPublication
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


FORMAT_PATH = "client/e2e/core/clm-caret-line-alignment-ef69c14b.spec.ts"
FORMATTED = 'if (!(node instanceof Text)) {\n    throw new Error("Expected plain editable text");\n}\n'


def _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, publication, first, *, refusal=False):
    """Exercise the broker with only lifecycle, executor transport and model offline."""
    import asyncio
    import json
    import subprocess
    from contextlib import asynccontextmanager, redirect_stdout
    from io import BytesIO, StringIO

    from auto_coder import opensandbox_broker as broker
    from auto_coder import opensandbox_broker_payload as payload
    from auto_coder.opensandbox_issue import _import_changes

    settings = broker.Settings(
        tmp_path / "unused",
        1001,
        1001,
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
        retain_codex_session=True,
        repair_test_case="value.txt",
        controller_version="codex-cli 0.179.0",
    )
    parsed = FixtureRequest.parse(request, settings)
    assert parsed.repair.publication == publication
    assert request["successor_paths"] == [FORMAT_PATH]
    head = parsed.repair.head
    assert head != publication.head and head == git(workspace, "rev-parse", "HEAD")
    sibling = tmp_path / "retained"
    sibling.mkdir()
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
                if mode == "prepare-successor":
                    assert uid == 1000
                    disposable, parent, tree = json.loads(argument)
                    assert (parent, tree) == (publication.head, git(workspace, "rev-parse", "HEAD^{tree}"))
                    payload._prepare(sibling, revision, frozenset(disposable), wire=True, parent=parent, successor_tree=tree)
                    assert git(checkout, "rev-parse", "HEAD") == head
                    assert git(checkout, "rev-list", "--all") == head
                    assert git(checkout, "remote") == ""
                    assert (checkout / FORMAT_PATH).read_text() == FORMATTED
                    events.append("checkout")
                else:
                    assert mode == "collect" and uid == 0
                    payload._emit_snapshot(payload._snapshot(checkout, head, frozenset(), set(), set()))
            emit(out.getvalue())

        async def command(self, argv, **_options):
            if argv[-1] == "--version":
                return "codex-cli 0.179.0"
            if argv[-1] == "--help":
                return "--listen <URL>\n--ws-auth <MODE>\n--ws-token-sha256 <HASH>"
            mode, _, revision, argument = argv[-4:]
            assert revision == head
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
        assert turn.prior == Evidence(first.sandbox_id, "thread-1", "turn-1")
        assert turn.current.sandbox == first.sandbox_id
        turn.before_resume()
        events.append("turn")
        (checkout / "counter.txt").write_text("partial\n" if refusal else "2\n")
        turn.current.thread, turn.current.turn = turn.prior.thread, "turn-2"
        return "CANNOT_FIX" if refusal else "ACTION_SUMMARY: Repaired counter"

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
        _import_changes(workspace, spool.read, lambda: None)
        return "repair-ack"

    # Reproduce the exact pre-upgrade lease schema, retaining private rows.
    journal.bind_closed_bridge(first, "attachment-digest", fresh=True)
    with sqlite3.connect(journal.path) as db:
        db.execute("ALTER TABLE leases DROP COLUMN repair_head")
        original = db.execute("SELECT * FROM codex_session").fetchone()
    reopened = LeaseJournal(journal.path, "scope")
    reopened.bind_closed_bridge(first, "attachment-digest", fresh=False)
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT * FROM codex_session").fetchone() == original
        assert db.execute("SELECT disposition,normal_ack,repair_head FROM leases").fetchall() == [("accepted-retained", "fixture-ack", "")]
    service = broker.Broker(settings, None, Lifecycle(), reopened)
    result = asyncio.run(service._run(parsed, spool, pack, handoff))
    assert result["status"] == "completed" and result["source_commit"] == head
    assert events == ["resume", "checkout", "turn", *([] if refusal else ["acceptance"]), "pause"]
    assert output == ("CANNOT_FIX" if refusal else "ACTION_SUMMARY: Repaired counter")
    assert (workspace / "counter.txt").read_text() == ("partial\n" if refusal else "2\n")
    with pytest.raises(BrokerError, match="consumed"):
        reopened.available_session(publication)
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT publication FROM codex_session").fetchone() == (json.dumps(vars(publication), sort_keys=True),)
        assert db.execute("SELECT sandbox,thread,turn,repair_sandbox,repair_turn,used FROM codex_session").fetchone() == (first.sandbox_id, "thread-1", "turn-1", first.sandbox_id, "turn-2", 1)
        assert db.execute("SELECT repair_head FROM leases WHERE job=?", (request["job_id"],)).fetchone() == (head,)
    return Evidence(first.sandbox_id, "thread-1", "turn-1"), OpenSandboxResult(output, durable_session=True)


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
    "ci_export_selector",
    "review_export_selector",
    "review_export_draft",
    "ci_export_closed",
    "ci_export_owner",
    "ci_export_draft",
)


@pytest.mark.parametrize(
    "case,advanced",
    [(case, False) for case in ("success", "retry", "stale_publication", "moved_head", "unknown_execution", "ci_refusal", "review", "review_refusal", "conflict_removed", "conflict_changed", *_EXPORT_DRIFT)]
    + [(case, True) for case in ("formatter", "ci_refusal", "review_formatter", "review_refusal", "review_hook_rewrite", "stale_result", "foreign", "concurrent", "wrong_tree", "merge", "wrong_parent", "multiple", "unavailable", *_EXPORT_DRIFT)],
)
def test_confirmed_issue_publication_controls_normal_ci_runner_and_repair_publisher(tmp_path, monkeypatch, case, advanced):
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
        if advanced:
            (workspace / FORMAT_PATH).parent.mkdir(parents=True)
            (workspace / FORMAT_PATH).write_text('if (!(node instanceof Text)) throw new Error("Expected plain editable text");\n')
            (workspace / "scripts").mkdir()
            (workspace / "scripts/test.sh").write_text('test "$(cat counter.txt)" = 2 && test "$(cat "$1")" = original\n')
        return OpenSandboxResult("ACTION_SUMMARY: Implemented counter", durable_session=True)

    branch = "issue-41-attempt-0" if advanced else "issue-41-attempt-2" if case == "retry" else "issue-41-attempt-1"
    source, remote, store, slots, initial_job = _completed_job(tmp_path, backend_name=OPENSANDBOX_PROVIDER, work_branch=branch, provider=initial, default_stores=case == "retry", attempt="2" if case == "retry" else None)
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
        elif case == "ci_export_closed":
            published["state"] = "closed"
        elif case == "ci_export_owner":
            monkeypatch.setattr(IssueDispatchGuard, "inspect", lambda *_args, **_kw: None)
        elif case.endswith("_draft"):
            published["draft"] = True
        elif case == "review_export_discussion":
            github.get_pr_review_threads_strict.return_value = [replace(discussion, is_resolved=True)]
        return size

    if "_export_" in case:
        monkeypatch.setattr(opensandbox_issue, "_source_pack", export_then_change)
    receipts = []

    def record_receipt(_broker, receipt):
        assert git(remote, "rev-parse", branch) == receipt.resulting_head
        assert receipt.admitted_head == head
        if advanced:
            with pytest.raises(BrokerError, match="contradicts"):
                journal.record_repair_publication(replace(receipt, admitted_head=bindings[0].head))
        journal.record_repair_publication(receipt)
        LeaseJournal(journal.path, "scope").record_repair_publication(receipt)
        with pytest.raises(BrokerError):
            journal.record_repair_publication(replace(receipt, job="0" * 64))
        with pytest.raises(BrokerError):
            journal.record_repair_publication(replace(receipt, resulting_head="0" * 40))
        receipts.append(receipt)

    def accept_repair(request, binding):
        waiting = journal.claim(replace(initial_request, job_id=request["job_id"], incarnation=request["execution_incarnation"], repair=RepairSource(binding, request["source_commit"], request.get("successor_tree", ""))), 180)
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
        if case == "review_hook_rewrite":
            hook = source / ".git/hooks/pre-commit"
            hook.write_text("#!/bin/sh\necho rewritten > counter.txt\ngit add counter.txt\n")
            hook.chmod(0o700)

        review_calls = []

        def review_execute(_self, request, workspace, identity, pack, _seconds, *, on_started):
            review_calls.append(request)
            assert git(workspace, "rev-parse", "HEAD") == head == identity["source_commit"]
            if advanced:
                _, result = _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, bindings[0], lease, refusal=case == "review_refusal")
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

    def execute(_self, request, workspace, identity, pack, _seconds, *, on_started):
        broker_entries.append(tuple(active))
        if advanced:
            prior, result = _offline_successor(monkeypatch, tmp_path, request, workspace, pack, journal, bindings[0], lease, refusal=case == "ci_refusal")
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
        assert store.get_result_artifact(completed.result_reference).output == "CANNOT_FIX"
        assert broker_calls == [Evidence("sandbox-1", "thread-1", "turn-1")] and not receipts
        assert git(remote, "show", f"{branch}:counter.txt") == "1"
        return
    if case not in ("success", "formatter", "stale_result"):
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
                journal.consume_session(bindings[0])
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


def test_missing_review_publication_cannot_restart_an_editor(tmp_path, monkeypatch):
    from auto_coder import local_review_repair as review

    monkeypatch.setattr(review, "_prepare_default_executor", lambda *_: pytest.fail("fallback editor"))
    request = review.LocalReviewRepairRequest("owner/repo", 17, "owner/repo", "issue-41-attempt-0", "a" * 40, ("finding",), "retained")
    outcome = review.execute_local_review_repair(request, store=LocalReviewRepairStore(tmp_path / "empty.sqlite"), local_job_id="job", opensandbox_session=True)
    assert outcome == review.LocalReviewRepairOutcome("publication_pending", "Exact OpenSandbox candidate unavailable")
