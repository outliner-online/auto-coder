"""Development admission and multi-assignment recovery with isolated API boundaries."""

import asyncio
import hashlib
import json
import os
import sqlite3
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from auto_coder import opensandbox_assignment_network as networks
from auto_coder import opensandbox_broker as broker
from auto_coder import opensandbox_closed_bridge as bridge
from auto_coder.execution_trace import EventKind, get_trace_collector
from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobState
from auto_coder.opensandbox_broker import Broker, BrokerError, FixtureRequest, LeaseJournal, Settings
from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER, BrokerIssueScope, OpenSandboxIssueError, _Broker, opensandbox_conflict_blocked, opensandbox_issue_owner
from auto_coder.opensandbox_native_session import Evidence
from auto_coder.opensandbox_session_binding import Admission, RepairPublication, SessionPublication, admission_digest
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, specification_pair_identity
from tests.test_dashboard_observability import _mounted_detail
from tests.test_issue_job_workspace import git
from tests.test_local_issue_destination import REPO, LocalRoute
from tests.test_opensandbox_broker import resource_profile
from tests.test_opensandbox_issue import IMAGE, broker_socket_path, edit

pytestmark = pytest.mark.usefixtures("_use_real_commands")


@pytest.fixture
def settings(tmp_path, monkeypatch, host, request):
    path = broker_socket_path(tmp_path, request)
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_REPOSITORY", "obsolete/selector")
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(path))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_BROKER_UID", str(os.getuid()))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", IMAGE)
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    yield Settings(
        path,
        1001,
        os.getuid(),
        tmp_path,
        "offline",
        tmp_path / "unused",
        IMAGE,
        REPO,
        0,
        "",
        tmp_path / "unused",
        tmp_path,
        "fixture",
        "tests/a",
        40000,
        60000,
        7200,
        resource_profile(tmp_path, monkeypatch, memory_gib=24),
        retain_codex_session=True,
        repair_test_case="tests/b",
        continuous=True,
        closed_bridge_receipts=tmp_path / "operator",
        closed_bridge_broker="c" * 64,
    )
    path.unlink(missing_ok=True)


def reopen(settings):
    return broker._open_journal(settings)


class Lifecycle:
    def __init__(self):
        self.states = {}
        self.removed = []

    async def require_auth(self):
        pass

    async def create(self, image, label, verifier, timeout, resources):
        assert resources.limits == {"cpu": "2", "memory": "6Gi"}
        assert image == IMAGE and timeout is None
        self.states[label] = "Running"
        return "box-" + label

    async def wait_ready(self, identifier, image, label):
        assert await self.lease_state(identifier, image, label) == "Running"

    async def _json(self, method, suffix, status):
        label = suffix.removeprefix("/box-")
        assert method == "GET" and status == 200
        return {"id": suffix[1:], "createdAt": "created", "metadata": {"autocoder-lease": label}, "image": {"uri": IMAGE}, "status": {"state": self.states[label]}}

    async def lease_state(self, identifier, image, label, **kwargs):
        assert (identifier, image) == ("box-" + label, IMAGE)
        return self.states[label]

    async def pause(self, identifier, image, label):
        assert await self.lease_state(identifier, image, label) == "Running"
        self.states[label] = "Paused"

    async def remove(self, identifier):
        assert self.states[identifier[4:]] == "Paused"
        self.removed.append(identifier)


def sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class HostBoundary:
    """Supply isolated public host observations in memory, never on a live path."""

    def __init__(self, state):
        self.state = state
        self.networks = {}
        self.change = lambda label, name, data: data

    def read(self, directory, name):
        label = directory.name
        assert directory == self.state / "operator" / label
        logs = self.state / label
        request = json.loads((logs / "network-request.jsonl").read_text())
        n = self.networks.setdefault(label, len(self.networks) + 1)
        route = dict(request, network=f"{n:064x}", subnet=f"10.0.{n}.0/24", broker_ip=f"10.0.{n}.1", registration_sha256=sha(label))
        peer = dict(sandbox="box-" + label, label=label, created_at="created", image=IMAGE, network=route["network"], container=sha("peer-" + label), ip=f"10.0.{n}.2", isolated=True)
        if name == "network.json":
            data = route
        elif name == "attachment.json":
            data = peer
        elif name.startswith("repair-"):
            data = dict(json.loads((logs / "closed-bridge-repair-request.jsonl").read_text().splitlines()[-1]), loopback_checks_passed=True)
        else:
            assert name.startswith("topology-")
            generation = name[9:-5]
            paused = logs / "closed-bridge-paused-request.jsonl"
            last = json.loads(paused.read_text().splitlines()[-1]) if paused.exists() else {}
            phase_digest = sha(peer)
            if generation == last.get("generation"):
                data = last
            else:
                lease = label
                if generation != label:
                    repair, phase_digest = self.read(directory, f"repair-{generation}.json")
                    lease = repair["repair_lease"]
                    assert generation == repair["repair_generation"]
                with sqlite3.connect(self.state / "leases.sqlite") as db:
                    job, incarnation, assignment = db.execute("SELECT job,incarnation,assignment FROM leases WHERE label=?", (lease,)).fetchone()
                data = dict(label=label, sandbox=peer["sandbox"], lease=lease, generation=generation, state="Running", job=job, incarnation=incarnation, admission_digest=json.loads(assignment)["digest"], network_sha256=sha(route), network=route["network"], subnet=route["subnet"])
            data.update(attachment_sha256=sha(peer), phase_sha256=phase_digest, members={route["broker"]: route["broker_ip"], peer["container"]: peer["ip"]})
        observed = self.change(label, name, data)
        return observed, sha(observed)


@pytest.fixture
def host(tmp_path, monkeypatch):
    boundary = HostBoundary(tmp_path)
    monkeypatch.setattr(networks, "_read_receipt", boundary.read)
    monkeypatch.setattr(bridge, "_read_receipt", boundary.read)
    return boundary


def continuous_worker(tmp_path, monkeypatch):
    route = LocalRoute(tmp_path, monkeypatch)
    route.llm_config = LLMBackendConfiguration.load_from_dict({"backend": {"order": [OPENSANDBOX_PROVIDER]}})
    return route


def test_two_worker_admissions_concurrent_socket_handoffs_reverse_publication_and_restart(settings, monkeypatch, tmp_path):
    route = continuous_worker(tmp_path, monkeypatch)
    route.github.get_branch_tip_sha_strict.side_effect = lambda repo, branch: git(route.remote, "rev-parse", "refs/heads/" + branch)
    ids = {}
    lifecycle = Lifecycle()
    journal = reopen(settings)
    service = Broker(settings, None, lifecycle, journal)
    requests = {}

    async def run():
        barrier = asyncio.Barrier(2)

        async def implement(_execd, _port, request, lease, spool, pack, progress, **kwargs):
            number = request.issue
            requests[number] = request
            record = route.jobs.get(ids[number])
            assert request.admission == Admission.from_job(record, None)
            assert kwargs["executor_host"] == await kwargs["authorize_executor"]()
            initial = json.loads((settings.state / lease.label / "closed-bridge-request.jsonl").read_text())
            assert initial["label"] == lease.label and initial["sandbox"] == lease.sandbox_id
            assert initial["subnet"] == kwargs["executor_host"][:-1] + "0/24"
            assert request.revision == (route.release if number == 1 else route.main)
            assert pack.read(4) == b"PACK"
            assert progress.on_started is not None
            await progress.on_started(f"fixture-model-{number}")
            await asyncio.wait_for(barrier.wait(), timeout=10)
            await service.reconcile()
            assert lifecycle.states[lease.label] == "Running"
            progress.native = Evidence(lease.sandbox_id, f"thread-{number}", f"turn-{number}")
            progress.output = f"ACTION_SUMMARY: Changed job {number}"
            change = edit("job.txt", f"changed {number}\n".encode())
            data = change.pop("data")
            header = json.dumps(change).encode()
            spool.write(struct.pack("!I", len(header)) + header + data + bytes(4))
            spool.seek(0)

        async def authenticated(_execd):
            pass

        monkeypatch.setattr(broker.Execd, "require_auth", authenticated)
        monkeypatch.setattr(service, "_implement", implement)
        async with await asyncio.start_unix_server(service.connection, path=settings.socket_path):
            for number in (1, 2):
                ids[number] = await asyncio.to_thread(route.admit, number)
            jobs = [route.jobs.get(job_id) for job_id in ids.values()]
            assert len({job.implementation_execution_id for job in jobs}) == len({job.adopted_specification_id for job in jobs}) == 2
            assert all(job.backend_name == OPENSANDBOX_PROVIDER and job.opensandbox_route for job in jobs)
            runner = route.runtime().new_runner(capacity=2)
            try:
                assert await asyncio.to_thread(runner.poll) == 2
            finally:
                await asyncio.to_thread(runner.close, wait=True)
            for n in (2, 1):
                job = route.jobs.get(ids[n])
                assert job.invocation_outcome == InvocationOutcome.COMPLETED, route.jobs.get_result_artifact(job.result_reference)
                manifest = json.loads(route.jobs.get_result_artifact(job.result_reference).output)
                assert manifest["output"] == f"ACTION_SUMMARY: Changed job {n}"
                assert manifest["opensandbox_durable_session"] is True
                result = await asyncio.to_thread(route.finalize, ids[n])
                assert (result.disposition, result.pr_number) == ("published", 100 + n), result
                assert git(route.remote, "show", f"{job.work_branch}:job.txt") == f"changed {n}"
                trace = get_trace_collector().get_snapshot(repository=REPO, item_type="issue", item_number=n)
                assert any(event.stage_id == "issue.opensandbox" and event.facts["job_id"] == ids[n] and event.facts["source_commit"] == job.source_commit for event in trace.events)
                calls = [event for event in trace.events if event.stage_id == "llm.local-execution"]
                assert [(event.kind, event.outcome, event.facts["model"], event.facts["invocation_id"]) for event in calls] == [
                    (EventKind.STAGE_STARTED.value, None, f"fixture-model-{n}", job.execution_incarnation),
                    (EventKind.STAGE_RESULT.value, "completed", f"fixture-model-{n}", job.execution_incarnation),
                ]
                with patch("auto_coder.dashboard.ui") as ui:
                    assert "OpenSandbox Issue execution" in _mounted_detail(ui, "issue", n, REPO)

    asyncio.run(run())
    assert set(requests) == {1, 2} and len(lifecycle.states) == 2 and set(lifecycle.states.values()) == {"Paused"}
    assert not route.prompts and len(route.creates) == 2
    route.reopen()
    restarted = reopen(settings)
    assert not restarted.active_leases()
    assert not route.jobs.issue_publications(REPO, 103)
    with sqlite3.connect(restarted.path) as db:
        assert db.execute("SELECT count(*) FROM closed_bridge").fetchone() == (2,)
        assert db.execute("SELECT count(DISTINCT network), count(DISTINCT subnet), count(DISTINCT container), count(DISTINCT registration) FROM assignment_networks").fetchone() == (2, 2, 2, 2)
        assert db.execute("SELECT count(*) FROM network_phases WHERE lease=generation").fetchone() == (2,)
        rows = db.execute("SELECT publication,lease_label FROM codex_session").fetchall()
    assert len(rows) == 2
    for raw, label in rows:
        pub = SessionPublication.parse(json.loads(raw))
        assert pub.job == ids[pub.issue] and pub.pr == 100 + pub.issue
        (owner,) = route.jobs.issue_publications(REPO, pub.pr)
        assert opensandbox_issue_owner(owner) and owner.job_id == pub.job
        assert restarted.available_session(pub) == Evidence("box-" + label, f"thread-{pub.issue}", f"turn-{pub.issue}")
        with pytest.raises(BrokerError):
            restarted.claim(requests[pub.issue], 120)


@pytest.mark.parametrize(
    "case",
    [
        "published",
        "published_unix",
        "published_repair_only",
        "ordinary_after_two",
        "ordinary_after_sync",
        "ordinary_after_revert",
        "merged_after_two",
        "lost_final_receipt",
        "lost_worker_ack",
        "fresh_no_change",
        "fresh_cannot_fix",
        "fresh_contradiction",
        "stale_after_export",
        "provider_refused",
        "lost_start_refusal",
        "delayed_refusal_pause",
        "lost_pending_start_refusal",
    ],
)
@pytest.mark.usefixtures("repair_controller_identity", "_use_real_sleep")
def test_operator_resubmission_starts_fresh_pr_assignment(settings, monkeypatch, tmp_path, case):
    from contextlib import asynccontextmanager, contextmanager
    from io import StringIO

    from click.testing import CliRunner

    from auto_coder import cli_commands_main
    from auto_coder import opensandbox_broker_payload as payload
    from auto_coder import opensandbox_issue, pr_processor
    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.ci_repair_authority import CIRepairAuthority
    from auto_coder.cli import main
    from auto_coder.cli_helpers import _ClientFactories, build_backend_manager
    from auto_coder.llm_backend_config import active_repo_context
    from auto_coder.local_pr_repair_job import LocalPRRepairOffer, local_pr_repair_evidence_identity, offer_local_pr_repair_job
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts
    from auto_coder.opensandbox_ci_repair import native_pr_history, reconcile_native_pr_cleanup
    from auto_coder.pr_automation_guard import PRCommitHistory
    from auto_coder.pr_repair_dispatch import RepairKind
    from auto_coder.util.github_action import DetailedChecksResult
    from tests.test_z_local_ci_repair_job import snapshot

    repair_only = case == "published_repair_only"
    ordinary_case = case in {"ordinary_after_two", "ordinary_after_sync", "ordinary_after_revert", "merged_after_two"}
    synchronous = case == "ordinary_after_sync"
    delayed_pause = case in {"delayed_refusal_pause", "lost_pending_start_refusal"}
    refused_start = delayed_pause or case in {"provider_refused", "lost_start_refusal"}
    terminal = {"fresh_no_change": "NO_CHANGE", "fresh_cannot_fix": "CANNOT_FIX"}.get(case)
    route = LocalRoute(tmp_path, monkeypatch)
    # Put the independent acceptance files in the original Issue's base.
    (route.writer / "tests").mkdir()
    (route.writer / "scripts").mkdir(exist_ok=True)
    for name in ("tests/a", "tests/b", "scripts/test.sh"):
        (route.writer / name).write_text("pinned acceptance\n")
    git(route.writer, "add", ".")
    git(route.writer, "commit", "-m", "Add fixture acceptance files")
    git(route.writer, "push", "origin", "HEAD:refs/heads/main")
    settings = replace(settings, controller_version="codex-cli 0.180.0")
    journal = reopen(settings)
    lifecycle = Lifecycle()
    service = Broker(settings, None, lifecycle, journal)
    methods = []
    tests = []
    threads = {}
    resumes = []
    readbacks = []
    refusal_readbacks = []
    successor_headers = []
    fail_pause_read = False
    lease_state = lifecycle.lease_state

    async def delayed_lease_state(*args, **kwargs):
        nonlocal fail_pause_read
        if fail_pause_read:
            fail_pause_read = False
            raise BrokerError("Fixture pause readback unavailable")
        return await lease_state(*args, **kwargs)

    lifecycle.lease_state = delayed_lease_state

    async def resume(identifier, image, label):
        assert await lifecycle.lease_state(identifier, image, label) == "Paused"
        resumes.append(label)
        lifecycle.states[label] = "Running"

    lifecycle.resume = resume

    async def offline(*_args, **_kw):
        pass

    run_id = "202"

    async def exercise(action, service):
        if case == "published_unix":
            settings.socket_path.unlink(missing_ok=True)
            async with await asyncio.start_unix_server(service.connection, path=settings.socket_path):
                return await asyncio.to_thread(action)
        # Run the same production framing over a byte pipe for offline replay and fault injection.
        import socket
        from queue import Empty, Queue

        loop = asyncio.get_running_loop()
        with monkeypatch.context() as transport, ThreadPoolExecutor(max_workers=1) as worker:
            async with asyncio.timeout(45), asyncio.TaskGroup() as group:
                connections = []

                class Pipe:
                    def __init__(self):
                        self.reader = asyncio.StreamReader(loop=loop)
                        self.outbound = Queue()
                        self.pending = b""
                        self.confirm = b""

                    def __enter__(self):
                        return self

                    def __exit__(self, *_):
                        self.shutdown(socket.SHUT_WR)

                    def settimeout(self, timeout):
                        self.timeout = timeout

                    def connect(self, path):
                        assert path == str(settings.socket_path)

                        def accept():
                            connections.append(group.create_task(service.connection(self.reader, self)))

                        loop.call_soon_threadsafe(accept)

                    def getsockopt(self, level, option, size):
                        assert (level, option, size) == (socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
                        return struct.pack("iII", os.getpid(), os.getuid(), os.getgid())

                    def sendall(self, data):
                        if data[4:5] == b"{" and struct.unpack("!I", data[:4])[0] == len(data) - 4:
                            header = json.loads(data[4:])
                            if "repair_retention" in header:
                                readbacks.append(header["repair_retention"])
                        if data.startswith(b'{"protocol"'):
                            header = json.loads(data)
                            if "successor_paths" in header:
                                successor_headers.append(header)
                        if case == "lost_worker_ack" and data == self.confirm:
                            return
                        loop.call_soon_threadsafe(self.reader.feed_data, bytes(data))

                    def recv(self, size):
                        if not self.pending:
                            try:
                                self.pending = self.outbound.get(timeout=self.timeout)
                            except Empty as exc:
                                raise TimeoutError("Broker pipe read timed out") from exc
                        result, self.pending = self.pending[:size], self.pending[size:]
                        return result

                    def shutdown(self, how):
                        assert how == socket.SHUT_WR
                        loop.call_soon_threadsafe(self.reader.feed_eof)

                    def get_extra_info(self, key):
                        assert key == "socket"
                        return self

                    def write(self, data):
                        if data[4:5] == b"{" and struct.unpack("!I", data[:4])[0] == len(data) - 4:
                            frame = json.loads(data[4:])
                            if "confirm" in frame:
                                self.confirm = bytes.fromhex(frame["confirm"])
                            if case in {"lost_final_receipt", "lost_worker_ack"} and self.confirm and "cleanup_confirmed" in frame:
                                return
                            if case == "lost_start_refusal" and frame.get("reason") == "provider_refused":
                                return
                            if case == "lost_pending_start_refusal":
                                if frame.get("reason") == "provider_refused" and frame["cleanup_confirmed"] is False:
                                    return
                                if "repair_retention" in frame:
                                    refusal_readbacks.append(frame["repair_retention"])
                        self.outbound.put(bytes(data))

                    def close(self):
                        self.outbound.put(b"")

                    drain = wait_closed = staticmethod(offline)

                transport.setattr(opensandbox_issue, "socket", SimpleNamespace(socket=lambda *_: Pipe(), **{name: getattr(socket, name) for name in ("AF_UNIX", "SOCK_STREAM", "SOL_SOCKET", "SO_PEERCRED", "SHUT_WR")}))
                result = worker.submit(action)
                # The offline sandbox can block asyncio's cross-thread wakeup socket.
                while not result.done() or any(not task.done() for task in connections):
                    await asyncio.sleep(0.01)
                return result.result()

    if ordinary_case:
        route.llm_config = LLMBackendConfiguration.load_from_dict({"backend": {"order": [OPENSANDBOX_PROVIDER]}})
        route.github.get_branch_tip_sha_strict.side_effect = lambda _, branch: git(route.remote, "rev-parse", f"refs/heads/{branch}")

        async def implement_issue(_execd, _port, request, lease, spool, pack, progress, **_kwargs):
            assert request.issue == 2 and not request.repair
            await progress.on_started(settings.model)
            progress.native = Evidence(lease.sandbox_id, "issue-thread", "issue-turn")
            progress.output = "ACTION_SUMMARY: Created the Issue publication"
            change = edit("job.txt", b"Original Issue publication\n")
            data = change.pop("data")
            header = json.dumps(change).encode()
            spool.write(struct.pack("!I", len(header)) + header + data + bytes(4))
            spool.seek(0)
            threads["issue-thread"] = [{"id": "issue-turn", "status": "completed", "error": None}]

        def publish_issue():
            job_id = route.admit(2)
            route.run(job_id)
            assert route.finalize(job_id).disposition == "published"
            return job_id

        with monkeypatch.context() as scope:
            scope.setattr(broker.Execd, "require_auth", offline)
            scope.setattr(service, "_implement", implement_issue)
            issue_id = asyncio.run(exercise(publish_issue, service))
        (issue_lease,) = lifecycle.states
    else:
        issue_id = route.admit(2)
        route.run(issue_id)
        assert route.finalize(issue_id).disposition == "published"
    original = route.jobs.get(issue_id)
    ref = original.work_branch
    number = 102
    head = git(route.remote, "rev-parse", ref)
    base = git(route.remote, "rev-parse", "main")
    exported = []

    def read(repository, pr):
        live = route.read(repository, pr)
        live["base"]["repo"]["id"] = 1
        live.update(user={"login": "controller", "type": "User", "id": 42}, title="Existing PR", labels=[], draft=False, changed_files=1)
        live["head"]["sha"] = "a" * 40 if case == "stale_after_export" and exported else git(route.remote, "rev-parse", ref)
        return live

    github = route.github
    github.get_pull_request_metadata_strict.side_effect = read
    github.get_pr_details.side_effect = lambda pr: pr
    github.get_pr_automation_history_strict.side_effect = lambda repo, pr: PRCommitHistory(read(repo, pr)["head"]["sha"], 0, ())
    github.get_authenticated_user_login.return_value = "controller"
    github.get_authenticated_controller_identity.return_value = None

    def direct_successor(repository, parent, successor):
        assert repository == REPO and git(route.remote, "show", "-s", "--format=%P", successor) == parent
        return git(route.remote, "rev-parse", f"{successor}^{{tree}}")

    github.get_direct_successor_tree_strict.side_effect = direct_successor
    ci = snapshot(head)
    authority = CIRepairAuthority(True, "current failure", head, replace(ci, subject=replace(ci.subject, repository=REPO, pr_number=number)))
    tested_head = head
    reply = terminal or ("NO_CHANGE" if case in {"lost_worker_ack", "fresh_contradiction"} else "ACTION_SUMMARY: Corrected CI")
    assert ManagedImplementationContracts(github).resolve_repair(REPO, number, original.adopted_specification_id).adoption.adoption_id == original.adopted_specification_id
    evidence = local_pr_repair_evidence_identity(original.adopted_specification_id, head, base, RepairKind.CI_FAILURE, authority.failure_identities)
    prior_offer = LocalPRRepairOffer(REPO, number, REPO, ref, head, REPO, "main", base, RepairKind.CI_FAILURE, "codex-exec-cloud", evidence, evidence, evidence, "{}", adopted_specification_id=original.adopted_specification_id)
    prior = offer_local_pr_repair_job(prior_offer, github, owner_admission=lambda *_: True, ci_authority=authority, store=route.jobs)
    claim = route.jobs.claim(prior.job_id, "offline-cloud-startup")
    assert claim.acquired and route.jobs.mark_provider_entered(claim)
    failed = route.jobs.persist_result_artifact(claim, InvocationOutcome.FAILED, "Cloud fixture: CODEX_HOME startup failed")
    assert failed and route.jobs.record_result(claim, InvocationOutcome.FAILED, failed.artifact_id, "Cloud startup failed")
    assert route.jobs.mark_downstream_pending(claim) and route.jobs.settle(claim, "Cloud startup failed")
    previous = route.jobs.get(prior.job_id)

    @contextmanager
    def current_ci(*_args, **_kwargs):
        yield authority

    monkeypatch.setattr(pr_processor, "current_ci_failure_authority", current_ci)
    monkeypatch.setattr("auto_coder.ci_repair_authority.current_ci_failure_authority", current_ci)
    monkeypatch.setattr(pr_processor, "get_detailed_checks_from_history", lambda *_a, **_kw: DetailedChecksResult(failed_checks=[{"name": "fixture-test"}]))
    if synchronous:
        from auto_coder.local_execution_boundary import get_current_local_execution_boundary

        def synchronous_edit(_prompt, **_kwargs):
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            (boundary.binding.workspace / "job.txt").write_text(corrected_text())
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return "ACTION_SUMMARY: Synchronous CI repair"

        def qwen_factory(factory, name):
            from unittest.mock import MagicMock

            client = MagicMock()
            client.config_backend = factory.config.get_backend_config(name)
            client.model_name = settings.model
            client.get_last_session_id.return_value = None
            client._run_llm_cli.side_effect = synchronous_edit
            return client

        monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", build_backend_manager)
        monkeypatch.setattr(_ClientFactories, "qwen", qwen_factory)
        monkeypatch.setattr(pr_processor, "_get_github_actions_logs", lambda *_a, **_kw: "")
    else:
        monkeypatch.setattr(pr_processor, "build_durable_ci_correction", lambda *_: pytest.fail("PR repair tried a synchronous editor"))
    monkeypatch.setattr(pr_processor, "check_pr_repair_exhaustion", lambda *_a, **_kw: None)
    pack_source = opensandbox_issue._source_pack

    def export(*args, **kwargs):
        size = pack_source(*args, **kwargs)
        exported.append(size)
        return size

    monkeypatch.setattr(opensandbox_issue, "_source_pack", export)
    ordinary_backend = OPENSANDBOX_PROVIDER if ordinary_case else "codex-exec-cloud"
    selected_backend_type = "qwen" if synchronous else OPENSANDBOX_PROVIDER
    route.llm_config = LLMBackendConfiguration.load_from_dict({"backend": {"order": [ordinary_backend]}, "backends": {"isolated-repair": {"backend_type": selected_backend_type, "model": settings.model}}})
    monkeypatch.setattr(cli_commands_main, "get_llm_config", lambda **_: route.llm_config)
    monkeypatch.setattr(cli_commands_main, "create_controller_client", lambda *_a, **_kw: github)
    monkeypatch.setattr(cli_commands_main, "_run_process_issues_daemon", lambda *_a: pytest.fail("Explicit repair started a daemon"))
    monkeypatch.setattr(pr_processor, "_handle_pr_merge", lambda *_a, **_kw: pytest.fail("Explicit repair entered normal merge processing"))
    complete_repair = AutomationEngine._complete_explicit_local_pr_repair

    def complete_with_merge_policy(engine, repo, result):
        assert engine.config.AUTO_MERGE is (not repair_only)
        assert engine.config.AUTO_MERGE_DEPENDABOT_PRS is True
        return complete_repair(engine, repo, result)

    monkeypatch.setattr(AutomationEngine, "_complete_explicit_local_pr_repair", complete_with_merge_policy)
    monkeypatch.setattr("auto_coder.cli.check_for_updates_and_restart", lambda: None)
    monkeypatch.setattr("auto_coder.cli.record_startup_options", lambda *_: None)
    monkeypatch.setattr("auto_coder.auth_utils.verify_github_access", lambda *_a, **_kw: True)
    monkeypatch.setattr("auto_coder.automation_engine.AutomationEngine._get_implementation_slots", lambda *_: route.slots)
    for name in ("setup_logger", "setup_progress_footer_logging", "start_health_monitoring"):
        monkeypatch.setattr(cli_commands_main, name, lambda *_a, **_kw: None)

    def local_root(remote_root):
        return tmp_path / Path(remote_root).name

    def corrected_text():
        if case == "ordinary_after_revert" and run_id == "203":
            return "Original Issue publication\n"
        return f"CI corrected ({run_id})\n"

    class OfflineExecd:
        def __init__(self, *_args):
            pass

        require_auth = start_background = staticmethod(offline)

        async def upload_source(self, name, stream):
            (local_root(Path(name).parent) / Path(name).name).write_bytes(stream.read())

        async def snapshot(self, argv, emit, *, uid):
            mode, root, revision, argument = argv[-4:]
            assert revision == tested_head
            sibling = local_root(root)
            wire = StringIO()
            emit_snapshot = payload._emit_snapshot
            with patch.object(payload, "_emit_snapshot", lambda entries: emit_snapshot(entries, stream=wire)):
                if mode == "prepare":
                    assert uid == 1000
                    payload._prepare(sibling, revision, frozenset(json.loads(argument)), wire=True)
                elif mode == "prepare-successor":
                    assert uid == 1000
                    disposable, predecessor, tree = json.loads(argument)
                    payload._prepare(sibling, revision, frozenset(disposable), wire=True, parent=predecessor, successor_tree=tree)
                else:
                    assert (mode, uid) == ("collect", 0)
                    payload._emit_snapshot(payload._snapshot(sibling / "checkout", revision, frozenset(), set(), set()))
            emit(wire.getvalue())

        async def command(self, argv, **_kwargs):
            if argv[-1] == "--version":
                return settings.controller_version
            if argv[-1] == "--help":
                return "--listen <URL>\n--ws-auth <MODE>\n--ws-token-sha256 <HASH>"
            mode, root, revision, argument = argv[-4:]
            assert revision == tested_head
            checkout = local_root(root) / "checkout"
            if mode == "init":
                checkout.parent.mkdir()
                return ""
            if mode == "resources":
                return json.dumps([200000, 100000, 6 << 30, 0, 0])
            if mode == "codex-distribution":
                return json.dumps("/usr/local/bin/codex")
            if mode == "test":
                tests.append(argument)
                return "0" if (checkout / "job.txt").read_text() == corrected_text() else "1"
            if mode == "read-changes":
                return json.dumps(payload._read_slice(checkout, revision, *json.loads(argument)))
            assert mode in {"executor-home", "seal-instance", "verify-instance"}

    @asynccontextmanager
    async def relay(_port, *, host, authorize):
        assert host == await authorize()
        yield "ws://fixture"

    async def app_server(_binary, home, _working, model, cwd, endpoint, bearer, prompt, output, *, turn_factory):
        reader = asyncio.StreamReader()
        rollout = home / "fresh-rollout"
        rollout.write_text("offline app-server rollout\n")
        environments = [{"environmentId": "fixture", "cwd": cwd}]
        checkout = local_root(Path(cwd).parent) / "checkout"
        thread_id = f"thread-{len(threads) + 1}"
        completed = {"id": f"turn-{202 + methods.count('turn/start')}", "status": "completed", "error": None}

        def send(frame):
            reader.feed_data(json.dumps(frame).encode() + b"\n")

        class AppServer:
            drain = staticmethod(offline)

            def write(self, data):
                nonlocal thread_id, fail_pause_read
                req = json.loads(data)
                method = req["method"]
                methods.append(method)
                if method == "initialized":
                    return
                if method == "thread/start":
                    threads[thread_id] = []
                elif method == "thread/resume":
                    thread_id = req["params"]["threadId"]
                    assert thread_id in threads
                thread = {"id": thread_id, "ephemeral": False, "status": {"type": "idle"}, "environments": environments, "turns": list(threads.get(thread_id, ())), "path": str(rollout)}
                metadata = {"thread": thread, "cwd": cwd, "model": model, "approvalPolicy": "never", "sandbox": {"type": "dangerFullAccess"}}
                replies = {
                    "initialize": {},
                    "environment/add": {},
                    "environment/info": {"cwd": "file://" + cwd},
                    "thread/start": metadata,
                    "thread/resume": metadata,
                    "thread/settings/update": {},
                    "turn/start": {"turn": {**completed, "status": "inProgress"}},
                    "thread/read": {"thread": thread},
                }
                if method == "thread/start" and refused_start and methods.count("thread/start") == 1:
                    fail_pause_read = delayed_pause
                    send({"id": req["id"], "error": {"code": -1, "message": "startup refused"}})
                    return
                send({"id": req["id"], "result": replies[method]})
                if method == "turn/start":
                    assert req["params"]["threadId"] == thread_id
                    assert git(checkout, "rev-parse", "HEAD") == tested_head
                    assert f"PR #{number}" in prompt and f"workflow:101:run:{run_id}:attempt:1" in prompt
                    if reply.startswith("ACTION_SUMMARY:"):
                        (checkout / "job.txt").write_text(corrected_text())
                    elif reply == "CANNOT_FIX" and run_id == "205":
                        (checkout / "job.txt").write_text("Tentative edit accompanying a refusal\n")
                    elif reply == "NO_CHANGE" and (case == "fresh_contradiction" or run_id == "206"):
                        (checkout / "job.txt").write_text("Tentative edit contradicting no change\n")
                    threads[thread_id].append(completed)
                    send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": completed["id"], "item": {"type": "agentMessage", "phase": "final_answer", "text": reply}}})
                    send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": completed}})

        return await turn_factory(reader, AppServer(), output, None).implement(model, cwd, endpoint, bearer, prompt)

    monkeypatch.setattr(broker, "Execd", OfflineExecd)
    monkeypatch.setattr(broker, "executor_relay", relay)
    monkeypatch.setattr(broker, "require_executor_auth", offline)
    monkeypatch.setattr(broker, "run_codex", app_server)
    receipt_path = tmp_path / "result.json"

    def submit():
        args = ["--force", "process-issues", "--repo", REPO, "--only", f"https://github.com/{REPO}/pull/{number}", "--retry", "--repair-backend", "isolated-repair", "--result-file", str(receipt_path)]
        if repair_only:
            args.append("--no-auto-merge")
        with active_repo_context(None):
            response = CliRunner().invoke(main, args, catch_exceptions=False)
        assert response.exit_code == 0, response.output
        return response

    response = asyncio.run(exercise(submit, service))
    assert response.exit_code == 0, response.output
    receipt = json.loads(receipt_path.read_text())
    assert (receipt["target_type"], receipt["target_number"], receipt["target_outcome"]) == ("pr", number, "deferred"), receipt
    assert receipt["repair"]["local_handoff"], receipt
    job = route.jobs.get(receipt["repair"]["local_handoff"]["job_id"])
    assert job and job.job_id != prior.job_id and job.backend_name == "isolated-repair", receipt
    assert job.provider_entered and len(exported) == (0 if synchronous else 1)
    assert route.jobs.get(prior.job_id) == previous and route.jobs.get(issue_id) == original
    assert route.llm_config.get_ordinary_priority_groups() == [[ordinary_backend]]
    assert len(route.creates) == 1 and git(route.remote, "rev-parse", "main") == base
    with sqlite3.connect(journal.path) as db:
        sessions = db.execute("SELECT pr_target,publication FROM codex_session WHERE pr_target>0").fetchall()
        leases = db.execute("SELECT job, issue, repair_head, disposition FROM leases WHERE issue<0").fetchall()
    if case == "stale_after_export":
        assert not sessions
        assert git(route.remote, "rev-parse", ref) == head
        assert receipt["editing_invocations"] == [] and tests == []
        assert not methods and not leases
        assert job.invocation_outcome is InvocationOutcome.FAILED and job.state is LocalJobState.SETTLED
        return
    invocation_evidence = [{"actions": None, "backend_alias": "isolated-repair", "backend_type": selected_backend_type, "model": settings.model, "purpose": "local-ci-repair"}]
    initial_methods = ["initialize", "initialized", "environment/add", "environment/info", "thread/start"]
    assert methods == ([] if synchronous else initial_methods if refused_start else [*initial_methods, "turn/start", "thread/read"])
    if case == "lost_worker_ack":
        assert job.invocation_outcome is InvocationOutcome.FAILED and job.state is LocalJobState.SETTLED
        assert git(route.remote, "rev-parse", ref) == head and not tests and not lifecycle.removed
        (retention,) = readbacks
        assert not journal.accepted_repair(retention)
        with sqlite3.connect(journal.path) as db:
            assert db.execute("SELECT pr_terminal FROM codex_session").fetchall() == [("pending",)]
        asyncio.run(exercise(submit, Broker(settings, None, lifecycle, reopen(settings))))
        retry = json.loads(receipt_path.read_text())
        blocked = route.jobs.get(retry["repair"]["local_handoff"]["job_id"])
        assert blocked.job_id != job.job_id and blocked.invocation_outcome is InvocationOutcome.FAILED
        assert methods == [*initial_methods, "turn/start", "thread/read"] and len(lifecycle.states) == 1
        assert git(route.remote, "rev-parse", ref) == head and not lifecycle.removed
        return
    assert receipt["editing_invocations"] == ([] if refused_start else invocation_evidence), receipt

    def select_ci(output, *, same_failure=False):
        nonlocal authority, tested_head, run_id, reply
        tested_head = git(route.remote, "rev-parse", ref)
        if not same_failure:
            run_id = str(int(run_id) + 1)
        next_ci = snapshot(tested_head)
        (failure,) = next_ci.facts
        next_failure = replace(failure, execution=replace(failure.execution, run_id=run_id))
        next_snapshot = replace(next_ci, subject=replace(next_ci.subject, repository=REPO, pr_number=number), facts=(next_failure,))
        authority = CIRepairAuthority(True, "next failure", tested_head, next_snapshot)
        reply = output

    def run_next(output, *, expected, same_failure=False):
        select_ci(output, same_failure=same_failure)
        asyncio.run(exercise(submit, Broker(settings, None, lifecycle, reopen(settings))))
        result = json.loads(receipt_path.read_text())
        following = route.jobs.get(result["repair"]["local_handoff"]["job_id"])
        assert following.state is LocalJobState.SETTLED and following.invocation_outcome is expected, result
        assert result["editing_invocations"] == invocation_evidence
        new_head = git(route.remote, "rev-parse", ref)
        if expected is InvocationOutcome.COMPLETED:
            assert (result["repair"]["disposition"], result["repair"]["input_head"], result["repair"]["resulting_head"]) == ("applied", tested_head, new_head)
            assert git(route.remote, "rev-parse", ref + "^") == tested_head
            assert git(route.remote, "show", f"{ref}:job.txt") == corrected_text().strip()
        else:
            assert new_head == tested_head
        return following, new_head

    if terminal or refused_start or case == "fresh_contradiction":
        assert (job.invocation_outcome, job.state) == (InvocationOutcome(terminal.lower()) if terminal else InvocationOutcome.FAILED, LocalJobState.SETTLED)
        assert git(route.remote, "rev-parse", ref) == head and not tests and not native_pr_history(route.jobs, REPO, number)
        (terminal_lease,) = lifecycle.states
        if delayed_pause:
            assert lifecycle.states == {terminal_lease: "Running"}
            pending_manifest = json.loads(route.jobs.get_result_artifact(job.result_reference).output)
            if case == "lost_pending_start_refusal":
                (query,) = readbacks
                assert refusal_readbacks == [{**query, "cleanup_confirmed": False}]
                assert pending_manifest["pending_pause_digest"] == query["admission_digest"]
                assert journal.start_refusal_pause({**query, "admission_digest": "b" * 64}) is None
            live_pending = read(REPO, number)
            live_pending.update(state="closed", merged=True, merged_at="2027-01-02T00:00:00Z", merge_commit_sha="d" * 40)
            github.get_pull_request_metadata_strict.side_effect = lambda *_: live_pending

            def pending_cleanup():
                return reconcile_native_pr_cleanup(route.jobs, github, REPO, number)

            assert not asyncio.run(exercise(pending_cleanup, service))
            pending_query = readbacks[-1]
            assert pending_manifest["pending_pause_digest"] == pending_query["admission_digest"]
            assert not journal.retired_start_refusal(pending_query)
            assert not lifecycle.removed and not journal.pending_cleanups()
            asyncio.run(Broker(settings, None, lifecycle, reopen(settings)).reconcile())
            assert journal.retired_start_refusal(pending_query)
            github.get_pull_request_metadata_strict.side_effect = read
        assert lifecycle.states == {terminal_lease: "Paused"} and not lifecycle.removed
        assert journal.pending_cleanups() == []
        with sqlite3.connect(journal.path) as db:
            assert db.execute("SELECT pr_terminal FROM codex_session").fetchall() == [("retired",)]

        if refused_start:
            manifest = json.loads(route.jobs.get_result_artifact(job.result_reference).output)
            assert manifest["observed_output"] == opensandbox_issue.START_REFUSAL and manifest["changed_files"] == []
            journal_entries = [json.loads(line) for line in (settings.state / f"{terminal_lease}.jsonl").read_text().splitlines()]
            assert any(entry.get("outcome") == "provider_refused" and "Codex refused thread/start" in entry["reason"] for entry in journal_entries)
            if case == "lost_start_refusal":
                (refusal,) = readbacks
                assert journal.retired_start_refusal(refusal)
                for key, wrong in (("source_commit", "a" * 40), ("execution_incarnation", str(uuid4())), ("admission_digest", "b" * 64), ("job_id", "c" * 64)):
                    assert not journal.retired_start_refusal({**refusal, key: wrong})
        if case == "fresh_contradiction":
            manifest = json.loads(route.jobs.get_result_artifact(job.result_reference).output)
            assert manifest["observed_output"] == "NO_CHANGE" and [name for name, _ in manifest["changed_files"]] == ["job.txt"]

        result_head = head
        if case != "fresh_cannot_fix":
            following, result_head = run_next("ACTION_SUMMARY: Corrected CI", expected=InvocationOutcome.COMPLETED, same_failure=True)
            (publication,) = native_pr_history(route.jobs, REPO, number)
            assert (publication.job, publication.admitted_head, publication.resulting_head) == (following.job_id, head, result_head)
            assert len(lifecycle.states) == 2 and not resumes and not lifecycle.removed
            assert methods.count("thread/start") == 2

        restarted_service = Broker(settings, None, lifecycle, reopen(settings))
        live = read(REPO, number)
        github.get_pull_request_metadata_strict.side_effect = lambda *_: live

        def cleanup_terminal():
            return reconcile_native_pr_cleanup(route.jobs, github, REPO, number)

        assert not asyncio.run(exercise(cleanup_terminal, restarted_service))
        live.update(state="closed", merged=True, merged_at="2027-01-02T00:00:00Z", merge_commit_sha="d" * 40)
        live["head"]["sha"] = "a" * 40
        assert not asyncio.run(exercise(cleanup_terminal, restarted_service))
        assert not lifecycle.removed and journal.pending_cleanups() == []
        live["head"]["sha"] = result_head
        if result_head != head:

            def unrelated_cleanup():
                with pytest.raises(OpenSandboxIssueError, match="disconnected"):
                    edge = dict(repository=REPO, pr=number + 1, ref=ref, job=following.job_id, incarnation=following.execution_incarnation, admitted_head=head, resulting_head=result_head)
                    _Broker.configured().authorize_merge_cleanup(dict(repository=REPO, pr=number, publication_attempt=job.job_id, head=result_head, merge=live["merge_commit_sha"], publication_lineage=[edge]))

            asyncio.run(exercise(unrelated_cleanup, restarted_service))
            assert not journal.pending_cleanups() and not lifecycle.removed
        assert asyncio.run(exercise(cleanup_terminal, restarted_service))
        if delayed_pause:
            assert readbacks == [pending_query] * (3 if case == "lost_pending_start_refusal" else 2)
            if case == "lost_pending_start_refusal":
                assert refusal_readbacks == [{**pending_query, "cleanup_confirmed": False}, {**pending_query, "cleanup_confirmed": False}, pending_query]
        assert not lifecycle.removed
        with sqlite3.connect(settings.resources.pool) as db:
            assert set(db.execute("SELECT * FROM bookings")) == {(label, 2, 6, 0) for label in lifecycle.states}
        asyncio.run(restarted_service.reconcile())
        assert set(lifecycle.removed) == {"box-" + label for label in lifecycle.states} and not journal.pending_cleanups()
        with sqlite3.connect(settings.resources.pool) as db:
            assert not db.execute("SELECT 1 FROM bookings").fetchall()
        return

    if ordinary_case:
        from auto_coder.invocation_admission import InvocationAdmissionGate
        from auto_coder.local_job_runner import LocalJobRunner
        from auto_coder.opensandbox_ci_repair import repair_history
        from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer
        from auto_coder.pr_repair_finalizer import PRRepairPublicationDisposition

        following, second = run_next("ACTION_SUMMARY: Repaired the second failure", expected=InvocationOutcome.COMPLETED)
        if case == "merged_after_two":
            from auto_coder.managed_work_settlement import _reconcile_retained_sandbox
            from auto_coder.specification_product_merge import product_merge_policy
            from auto_coder.specification_work_state import FinalTarget

            policy = product_merge_policy(github)
            role = policy.contracts.product_role(REPO, number, require_managed=True)
            state = policy.work.work(REPO, original.target_number)
            tree = git(route.remote, "rev-parse", f"{second}^{{tree}}")
            merge = git(route.remote, "commit-tree", tree, "-p", base, "-p", second, "-m", "Native product merge")
            verification = f"external-delivery:{role.binding_id}:{state.generation}:{merge}"
            target = FinalTarget("pr", REPO, role.target_branch, second, number, role.binding_id, verification)
            terminal_delivery = policy.work.record_external_delivery(state, target, merge, apply=True)
            live = read(REPO, number)
            github.get_pull_request_metadata_strict.side_effect = lambda *_: live
            restarted_service = Broker(settings, None, lifecycle, reopen(settings))

            def settle_merge():
                _reconcile_retained_sandbox(github, terminal_delivery)
                return reconcile_native_pr_cleanup(route.jobs, github, REPO, number)

            assert not asyncio.run(exercise(settle_merge, restarted_service))
            assert not journal.pending_cleanups() and not lifecycle.removed
            live.update(state="closed", merged=True, merged_at="2027-01-02T00:00:00Z", merge_commit_sha=merge)
            assert asyncio.run(exercise(settle_merge, restarted_service))
            assert {label for _, label, _ in journal.pending_cleanups()} == set(lifecycle.states)
            assert not lifecycle.removed
            asyncio.run(restarted_service.reconcile())
            assert set(lifecycle.removed) == {"box-" + label for label in lifecycle.states}
            with sqlite3.connect(settings.resources.pool) as db:
                assert not db.execute("SELECT 1 FROM bookings").fetchall()
            return
        if case == "ordinary_after_revert":
            assert not git(route.remote, "diff", "--name-only", head, second)
        select_ci("ACTION_SUMMARY: Ordinary Issue-session repair")
        publisher = build_pr_repair_finalizer(github, route.jobs, lambda *_: True, route.slots)
        adapters = build_pr_local_job_adapters(github, route.engine.config, route.jobs)

        def ordinary_repair():
            context = pr_processor.LocalPRRepairContext(route.jobs, "ordinary-issue-repair")
            with pr_processor.local_pr_repair_context(context):
                offered = pr_processor._offer_selected_local_pr_repair(REPO, read(REPO, number), RepairKind.CI_FAILURE, github, ci_authority=authority, explicit_local_checkout=True)
            assert offered.local_handoff, offered.reason
            runner = LocalJobRunner(route.jobs, InvocationAdmissionGate(), repository=REPO, capacity=1, adapters=adapters, job_ids=frozenset({offered.receipt}))
            try:
                assert runner.poll() == 1
            finally:
                runner.close(wait=True)
            result = publisher.finalize(offered.receipt)
            assert result.disposition is PRRepairPublicationDisposition.PUBLISHED, result
            return route.jobs.get(offered.receipt)

        ordinary = asyncio.run(exercise(ordinary_repair, Broker(settings, None, lifecycle, reopen(settings))))
        assert ordinary.backend_name == OPENSANDBOX_PROVIDER and ordinary.invocation_outcome is InvocationOutcome.COMPLETED
        assert git(route.remote, "rev-parse", f"{ref}^") == second
        if case == "ordinary_after_revert":
            (header,) = successor_headers
            assert header["successor_paths"] == ["job.txt"]
            empty_paths = {**header, "successor_paths": []}
            empty_paths["admission_digest"] = admission_digest(empty_paths)
            assert len(FixtureRequest.parse(empty_paths, settings).repair.lineage) == 2
            protected_paths = {**header, "successor_paths": [settings.repair_test_case]}
            protected_paths["admission_digest"] = admission_digest(protected_paths)
            with pytest.raises(BrokerError, match="protected successor"):
                FixtureRequest.parse(protected_paths, settings)
        native_leases = [label for label in lifecycle.states if label != issue_lease]
        assert resumes == [*native_leases, issue_lease]
        assert [turn.job for turn in native_pr_history(route.jobs, REPO, number)] == ([] if synchronous else [job.job_id, following.job_id])
        with sqlite3.connect(journal.path) as db:
            (raw,) = db.execute("SELECT publication FROM codex_session WHERE lease_label=?", (issue_lease,)).fetchone()
        issue_publication = SessionPublication.parse(json.loads(raw))
        assert [turn.job for turn in repair_history(route.jobs, ordinary, issue_publication, include_current=True)] == [ordinary.job_id]
        assert reopen(settings).available_session(issue_publication).history == ("issue-turn", "turn-202" if synchronous else "turn-204")

        if native_leases:
            restarted_service = Broker(settings, None, lifecycle, reopen(settings))
            live = read(REPO, number)
            github.get_pull_request_metadata_strict.side_effect = lambda *_: live

            def cleanup_native():
                return reconcile_native_pr_cleanup(route.jobs, github, REPO, number)

            assert not asyncio.run(exercise(cleanup_native, restarted_service))
            live.update(state="closed", merged=True, merged_at="2027-01-02T00:00:00Z", merge_commit_sha="d" * 40)
            assert asyncio.run(exercise(cleanup_native, restarted_service))
            assert not lifecycle.removed
            asyncio.run(restarted_service.reconcile())
            assert lifecycle.removed == ["box-" + label for label in native_leases]
            with sqlite3.connect(settings.resources.pool) as db:
                assert db.execute("SELECT * FROM bookings").fetchall() == [(issue_lease, 2, 6, 0)]
        return

    if case == "lost_final_receipt":
        (retention,) = readbacks
        assert journal.accepted_repair(retention)
        for field, wrong in (("source_commit", "a" * 40), ("ack", "b" * 64), ("admission_digest", "c" * 64), ("execution_incarnation", str(uuid4()))):
            assert not journal.accepted_repair({**retention, field: wrong})
    assert tests == [settings.repair_test_case] and leases == [(job.job_id, -number, "", "accepted-retained")]
    assert job.invocation_outcome is InvocationOutcome.COMPLETED and job.state is LocalJobState.SETTLED
    candidate = receipt["repair"]["resulting_head"]
    [(target, binding)] = sessions
    assert target == number
    assert json.loads(binding) == dict(kind="pr-ci-repair", repository=REPO, pr=number, job=job.job_id, incarnation=job.execution_incarnation, source=head, ref=ref, head=candidate)
    assert (receipt["repair"]["disposition"], receipt["repair"]["input_head"], git(route.remote, "rev-parse", ref), git(route.remote, "rev-parse", ref + "^")) == ("applied", head, candidate, head)
    assert git(route.remote, "show", f"{ref}:job.txt") == corrected_text().strip()
    trace = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=number)
    (invocation,) = [event for event in trace.events if event.stage_id == "llm.local-execution" and event.kind == EventKind.STAGE_RESULT.value and event.facts["invocation_id"] == job.execution_incarnation]
    (admitted,) = [event for event in trace.events if event.stage_id == "pr.repair-delegation" and event.execution_id == invocation.execution_id and event.facts["admission_status"] == "admitted"]
    assert invocation.execution_id == admitted.execution_id
    assert (invocation.facts["backend_type"], invocation.facts["invocation_mode"], invocation.facts["invocation_id"]) == (OPENSANDBOX_PROVIDER, "fresh", job.execution_incarnation)
    with patch("auto_coder.dashboard.ui") as ui:
        summary = _mounted_detail(ui, "pr", number, REPO)
        assert "isolated-repair" in summary

    (publication,) = native_pr_history(route.jobs, REPO, number)
    assert (publication.job, publication.admitted_head, publication.resulting_head) == (job.job_id, head, candidate)
    restarted = reopen(settings)
    (original_lease,) = lifecycle.states
    sandbox = "box-" + original_lease
    binding = broker.PRSessionPublication.parse(json.loads(binding))
    assert restarted.available_session(binding) == Evidence(sandbox, "thread-1", "turn-202")
    with pytest.raises(BrokerError, match="unavailable"):
        restarted.available_session(replace(binding, pr=number + 1))

    if case in {"published", "published_unix"}:
        following, second = run_next("ACTION_SUMMARY: Repaired the second failure", expected=InvocationOutcome.COMPLETED)
        empty, _ = run_next("NO_CHANGE", expected=InvocationOutcome.NO_CHANGE)
        refused, _ = run_next("CANNOT_FIX", expected=InvocationOutcome.CANNOT_FIX)
        refusal = route.jobs.get_execution_result_artifact(refused.job_id, refused.execution_incarnation)
        assert [name for name, _ in json.loads(refusal.output)["changed_files"]] == ["job.txt"]
        contradictory, _ = run_next("NO_CHANGE", expected=InvocationOutcome.FAILED)
        contradiction = json.loads(route.jobs.get_result_artifact(contradictory.result_reference).output)
        assert contradiction["observed_output"] == "NO_CHANGE" and [name for name, _ in contradiction["changed_files"]] == ["job.txt"]
        recovered, candidate = run_next("ACTION_SUMMARY: Repaired after terminal turns", expected=InvocationOutcome.COMPLETED, same_failure=True)
        history = native_pr_history(route.jobs, REPO, number)
        assert [(turn.job, turn.admitted_head, turn.resulting_head) for turn in history] == [
            (job.job_id, head, publication.resulting_head),
            (following.job_id, publication.resulting_head, second),
            (empty.job_id, second, second),
            (refused.job_id, second, second),
            (contradictory.job_id, second, second),
            (recovered.job_id, second, candidate),
        ]
        assert resumes == [original_lease] * 5 and len(lifecycle.states) == 1 and not lifecycle.removed
        assert methods.count("thread/resume") == 5 and methods.count("thread/start") == 1
        assert reopen(settings).available_session(binding).history == tuple(f"turn-{number}" for number in range(202, 208))
        trace = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=number)
        continued = [event for event in trace.events if event.stage_id == "llm.local-execution" and event.kind == EventKind.STAGE_RESULT.value and event.facts.get("invocation_id") == following.execution_incarnation]
        assert [event.facts["invocation_mode"] for event in continued] == ["continuation"]

    live = read(REPO, number)
    github.get_pull_request_metadata_strict.side_effect = lambda *_: live
    restarted_service = Broker(settings, None, lifecycle, restarted)

    def cleanup():
        return reconcile_native_pr_cleanup(route.jobs, github, REPO, number)

    assert not asyncio.run(exercise(cleanup, restarted_service))
    live.update(state="closed", merged=True, merged_at="2027-01-02T00:00:00Z", merge_commit_sha="d" * 40)
    live["head"]["sha"] = head
    assert not asyncio.run(exercise(cleanup, restarted_service))
    assert restarted.pending_cleanups() == [] and lifecycle.removed == []
    live["head"]["sha"] = candidate
    assert asyncio.run(exercise(cleanup, restarted_service))
    assert restarted.pending_cleanups() == [(sandbox, original_lease, "pending")]
    asyncio.run(restarted_service.reconcile())
    assert restarted.pending_cleanups() == [] and lifecycle.removed == [sandbox]


@pytest.mark.usefixtures("repair_controller_identity")
def test_ordinary_continuous_conflicts_publish_exact_owner_and_clean_up(settings, monkeypatch, tmp_path):
    from auto_coder import development_pr_admission as fence
    from auto_coder import pr_processor
    from auto_coder.invocation_admission import InvocationAdmissionGate
    from auto_coder.local_job_runner import LocalJobRunner
    from auto_coder.managed_work_settlement import _reconcile_retained_sandbox
    from auto_coder.opensandbox_broker_payload import _prepare
    from auto_coder.opensandbox_ci_repair import repair_history
    from auto_coder.pr_automation_guard import PRCommitHistory
    from auto_coder.pr_local_job_runtime import build_pr_local_job_adapters, build_pr_repair_finalizer
    from auto_coder.pr_repair_dispatch import RepairDisposition
    from auto_coder.pr_repair_finalizer import PRRepairPublicationDisposition
    from auto_coder.specification_product_merge import product_merge_policy
    from auto_coder.specification_work_state import FinalTarget

    route = continuous_worker(tmp_path, monkeypatch)
    github = route.github
    config = route.engine.config
    config.AUTO_MERGE = False
    config.pr_review_thread_gate = False
    monkeypatch.setattr(fence, "REPOSITORY", REPO)
    github.get_authenticated_controller_identity.return_value = None
    github.get_authenticated_user_login.return_value = "controller"
    monkeypatch.setattr(github, "get_pr_labels", lambda *_: [], raising=False)
    github.get_branch_tip_sha_strict.side_effect = lambda repo, branch: git(route.remote, "rev-parse", "refs/heads/" + branch) if repo == REPO else pytest.fail("cross-repository ref read")
    journal = reopen(settings)
    resumes = []
    turns = []
    wakes = []

    class ConflictLifecycle(Lifecycle):
        async def resume(self, identifier, image, label):
            assert await self.lease_state(identifier, image, label) == "Paused"
            resumes.append(identifier)
            self.states[label] = "Running"

    lifecycle = ConflictLifecycle()
    service = Broker(settings, None, lifecycle, journal)

    async def authenticated(_execd):
        pass

    async def implement(_execd, _port, request, lease, spool, pack, progress, **kwargs):
        assert kwargs["executor_host"] == await kwargs["authorize_executor"]()
        job = route.jobs.get(request.job_id)
        assert request.admission == Admission.from_job(job, request.repair)
        if request.repair:
            assert request.issue == 1
            original, sibling = owners[1], owners[2]
            assert request.repair.publication == original and request.repair.publication != sibling
            claim = route.jobs.get_pr_repair_claim(job.job_id)
            assert request.repair.head == request.revision == claim.head_sha
            assert claim.base_identity == git(route.remote, "rev-parse", "refs/heads/" + claim.base_ref)
            sandbox = tmp_path / "retained-editor"
            sandbox.mkdir()
            (sandbox / "source.pack").write_bytes(pack.read())
            _prepare(sandbox, request.revision, frozenset(), merge_tree=request.merge_tree)
            checkout = sandbox / "checkout"
            assert git(checkout, "rev-parse", "HEAD") == original.head
            assert "<<<<<<< HEAD\nimplementation 1\n=======\nlatest conflicting base\n>>>>>>>" in (checkout / "value.txt").read_text()
            prior = journal.consume_session(original, lease)
            assert prior == Evidence(lease.sandbox_id, "thread-1", "turn-1")
            turns.append(prior)
            progress.native = Evidence(prior.sandbox, prior.thread, "conflict-turn")
            content = b"merged continuous conflict\n"
        else:
            assert pack.read(4) == b"PACK"
            await progress.on_started(f"fixture-model-{request.issue}")
            progress.native = Evidence(lease.sandbox_id, f"thread-{request.issue}", f"turn-{request.issue}")
            content = f"implementation {request.issue}\n".encode()
        progress.output = "ACTION_SUMMARY: Updated value.txt"
        record = edit("value.txt", content)
        data = record.pop("data")
        header = json.dumps(record).encode()
        spool.write(struct.pack("!I", len(header)) + header + data + bytes(4))
        spool.seek(0)

    monkeypatch.setattr(broker.Execd, "require_auth", authenticated)
    monkeypatch.setattr(service, "_implement", implement)
    owners = {}

    def refresh(repository, number):
        snapshot = route.read(repository, number)
        snapshot["base"]["repo"]["id"] = 1
        head = snapshot["head"]
        head["sha"] = git(route.remote, "rev-parse", "refs/heads/" + head["ref"])
        snapshot.update(title="Retained conflict", labels=[], draft=False, changed_files=1, mergeable=False, mergeStateStatus="DIRTY", user={"login": "controller", "id": 42, "type": "User"})
        return snapshot

    def process(number):
        current = refresh(REPO, number)
        with fence.development_pr_scope(fence.DevelopmentPRAdmission(number, current["head"]["sha"])):
            return pr_processor.process_pull_request(github, config, REPO, current, local_repair_context=pr_processor.LocalPRRepairContext(route.jobs, f"conflict-execution-{number}"))

    def admit_conflict(number):
        result = process(number)
        assert result.repair_result is not None, (result.actions_taken, result.error)
        assert result.repair_result.disposition is RepairDisposition.DEFERRED
        assert result.repair_result.local_handoff is not None, result.repair_result.reason
        job = route.jobs.get(result.repair_result.receipt)
        assert job.kind is LocalJobKind.PR_MERGE_CONFLICT and job.opensandbox_route
        assert job.backend_name == OPENSANDBOX_PROVIDER
        return job

    def run_conflict(job):
        adapters = build_pr_local_job_adapters(github, config, route.jobs, repository_path=route.source, conflict_editor_factory=lambda *_: pytest.fail("replacement editor invoked"))
        runner = LocalJobRunner(route.jobs, InvocationAdmissionGate(), repository=REPO, capacity=1, adapters=adapters, job_ids=frozenset({job.job_id}))
        try:
            assert runner.poll() == 1
        finally:
            runner.close(wait=True)
        return route.jobs.get(job.job_id)

    def finalize(job):
        publisher = build_pr_repair_finalizer(github, route.jobs, lambda *args: wakes.append(args) or True)
        claim = route.jobs.get_pr_repair_claim(job.job_id)
        with fence.development_pr_scope(fence.DevelopmentPRAdmission(job.target_number, claim.head_sha)):
            return publisher.finalize(job.job_id)

    async def exercise():
        async with await asyncio.start_unix_server(service.connection, path=settings.socket_path):
            for number in (1, 2):
                job_id = await asyncio.to_thread(route.admit, number)
                await asyncio.to_thread(route.run, job_id)
                initial = await asyncio.to_thread(route.finalize, job_id)
                assert (initial.disposition, initial.pr_number) == ("published", 100 + number), initial
            with sqlite3.connect(journal.path) as db:
                for (raw,) in db.execute("SELECT publication FROM codex_session"):
                    publication = SessionPublication.parse(json.loads(raw))
                    owners[publication.issue] = publication

            native_api = github.api_for.side_effect

            def api_for(repository, **kwargs):
                if repository == REPO and kwargs.get("required_permissions") == {"pull_requests": "read"}:
                    pulls = SimpleNamespace(get=lambda _owner, _repo, *, pull_number: refresh(REPO, pull_number))
                    return SimpleNamespace(pulls=pulls)
                return native_api(repository, **kwargs)

            github.api_for.side_effect = api_for
            github.get_pull_request_metadata_strict.side_effect = refresh
            github.get_pr_automation_history_strict.side_effect = lambda repo, number: PRCommitHistory(refresh(repo, number)["head"]["sha"], 0, ())
            monkeypatch.setattr(pr_processor, "_resolve_cloud_conflict_origin", lambda *_: pytest.fail("Cloud fallback for a retained owner"))

            route.llm_config = LLMBackendConfiguration.load_from_dict({"backend": {"order": ["codex"]}})
            route.advance("first conflicting base")
            with monkeypatch.context() as scope:
                scope.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(tmp_path / "different.sock"))
                deferred = await asyncio.to_thread(process, owners[1].pr)
                assert deferred.outcome.value == "deferred", (deferred.actions_taken, deferred.error)
                assert deferred.repair_result is None or deferred.repair_result.local_handoff is None
                assert not route.jobs.discover_unsettled()

            old = await asyncio.to_thread(admit_conflict, owners[1].pr)
            route.advance("latest conflicting base")
            stale = await asyncio.to_thread(run_conflict, old)
            assert stale.invocation_outcome is InvocationOutcome.SUPERSEDED and not stale.provider_entered
            assert (await asyncio.to_thread(finalize, stale)).disposition is PRRepairPublicationDisposition.STALE
            assert resumes == turns == wakes == []

            git(route.writer, "switch", "-C", "clean-base", "origin/main")
            (route.writer / "base-only.txt").write_text("main advanced independently\n")
            git(route.writer, "add", "base-only.txt")
            git(route.writer, "commit", "-m", "Advance ordinary main")
            git(route.writer, "push", "origin", "HEAD:refs/heads/main")

            for number in (1, 2):
                original = owners[number]
                current = refresh(REPO, original.pr)
                base = github.get_branch_tip_sha_strict(REPO, current["base"]["ref"])
                assert current["base"]["sha"] != base
                job = await asyncio.to_thread(admit_conflict, original.pr)
                claim = route.jobs.get_pr_repair_claim(job.job_id)
                assert (claim.head_sha, claim.base_identity) == (original.head, base)
                completed = await asyncio.to_thread(run_conflict, job)
                assert completed.invocation_outcome is InvocationOutcome.COMPLETED, completed.diagnostic
                assert completed.provider_entered == (number == 1)
                trace = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=original.pr)
                invocations = [event for event in trace.events if event.stage_id == "llm.local-execution" and event.kind == EventKind.STAGE_RESULT.value and event.facts["invocation_id"] == completed.execution_incarnation]
                assert [event.facts["invocation_mode"] for event in invocations] == (["continuation"] if number == 1 else [])
                published = await asyncio.to_thread(finalize, completed)
                assert published.disposition is PRRepairPublicationDisposition.PUBLISHED, published
                candidate = published.candidate_sha
                assert git(route.remote, "rev-list", "--parents", "-n", "1", original.ref).split() == [candidate, original.head, base]
                assert wakes[-1] == (REPO, original.pr, candidate)
                history = repair_history(route.jobs, replace(route.jobs.get(job.job_id), job_id=""), original)
                assert [receipt.resulting_head for receipt in history] == ([candidate] if number == 1 else [])
                current_turns = reopen(settings).available_session(original).history
                assert current_turns == (("turn-1", "conflict-turn") if number == 1 else ("turn-2",))
                tree = git(route.remote, "rev-parse", f"{candidate}^{{tree}}")
                native_merge = git(route.remote, "commit-tree", tree, "-p", base, "-p", candidate, "-m", "Native product merge")
                cleanup = {**proof(original, candidate), "merge": native_merge}
                client = _Broker(str(settings.socket_path), settings.worker_uid, settings.image)
                with pytest.raises(OpenSandboxIssueError):
                    await asyncio.to_thread(client.authorize_merge_cleanup, {**cleanup, "head": original.head})
                policy = product_merge_policy(github)
                role = policy.contracts.product_role(REPO, original.pr, require_managed=True)
                state = policy.work.work(REPO, number)
                assert role.publication_attempt == original.job
                verification = f"external-delivery:{role.binding_id}:{state.generation}:{native_merge}"
                target = FinalTarget("pr", REPO, role.target_branch, candidate, original.pr, role.binding_id, verification)
                terminal = policy.work.record_external_delivery(state, target, native_merge, apply=True)
                await asyncio.to_thread(_reconcile_retained_sandbox, github, terminal)
                assert len(journal.pending_cleanups()) == number - 1
                route.published[original.ref].update(state="closed", merged=True, merged_at="2027-01-01T00:00:00Z", merge_commit_sha=native_merge)
                await asyncio.to_thread(_reconcile_retained_sandbox, github, terminal)
                assert len(journal.pending_cleanups()) == number
                if number == 1:
                    assert reopen(settings).available_session(owners[2]).thread == "thread-2"
            assert len(turns) == len(resumes) == 1 and resumes == [turns[0].sandbox]
            assert len(wakes) == 2

    asyncio.run(exercise())
    restarted = reopen(settings)
    assert len(restarted.pending_cleanups()) == 2
    asyncio.run(Broker(settings, None, lifecycle, restarted).reconcile())
    assert not reopen(settings).pending_cleanups()
    assert len(lifecycle.removed) == 2 and set(lifecycle.removed) == {"box-" + label for label in lifecycle.states}
    assert not route.prompts


def test_pr_conflicts_are_scoped_to_opensandbox_ownership(settings, monkeypatch, tmp_path):
    route = continuous_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True, continuous=True))
    first, second = route.admit(1), route.admit(2)
    with sqlite3.connect(route.jobs.path) as db:
        db.execute("UPDATE local_jobs SET diagnostic='pr:101' WHERE job_id IN (?,?)", (first, second))
    assert opensandbox_conflict_blocked(REPO, 101, route.jobs)
    assert not opensandbox_conflict_blocked(REPO, 102, route.jobs)


@pytest.mark.parametrize("drift", ["socket", "lost", "channel", "image"])
def test_admitted_issue_cannot_switch_routes_at_restart(settings, monkeypatch, tmp_path, drift):
    route = continuous_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True, continuous=True))
    job_id = route.admit()
    if drift == "socket":
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", "/unrelated")
    elif drift == "lost":
        monkeypatch.delenv("AUTO_CODER_OPENSANDBOX_SOCKET")
    elif drift == "channel":
        monkeypatch.setenv("AUTO_CODER_CHANNEL", "beta")
    else:
        monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", IMAGE.removesuffix("a" * 64) + "f" * 64)
    route.reopen()
    runner = route.runtime().new_runner(capacity=1)
    try:
        assert runner.poll() == 1
    finally:
        runner.close(wait=True)
    job = route.jobs.get(job_id)
    assert job.state == LocalJobState.PENDING and not job.provider_entered and not job.result_reference
    assert not route.prompts and not route.creates and not route.pushes


def admission_frame(number, publication=None, kind=LocalJobKind.PR_CI_FAILURE, *, adoption=None, attempt="0"):
    pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity(REPO, 1, "main"), ResolvedRepositoryIdentity("owner/spec", 2, "main"), "owner/spec")
    adoption = adoption or f"adoption-{number}"
    if publication:
        offer = LocalJobOffer(kind, REPO, publication.pr, uuid4().hex, OPENSANDBOX_PROVIDER, "repair inputs", "" if kind == LocalJobKind.PR_REVIEW_CORRECTION else uuid4().hex, adopted_specification_id=adoption)
    else:
        offer = LocalJobOffer(LocalJobKind.ISSUE_IMPLEMENTATION, REPO, number, attempt, OPENSANDBOX_PROVIDER, "issue inputs", uuid4().hex, "owner/spec", "main", "main", specification_pair_identity(pair), adoption)
    admission = Admission(offer.kind.value, offer.backend_name, adoption, offer.upstream_attempt, uuid4().hex, offer.implementation_execution_id, offer.input_identity, offer.specification_pair_identity, "main", False)
    header = dict(
        protocol=broker._PROTOCOL,
        repository=REPO,
        image=IMAGE,
        job_id=offer.job_id,
        execution_incarnation=str(uuid4()),
        source_commit=publication.head if publication else f"{number:040x}",
        issue_number=number,
        work_branch=f"issue-{number}-attempt-{attempt}",
        prompt=offer.invocation_input,
        source_size=1,
        lease_seconds=7260,
        durable_session=True,
        admission=asdict(admission),
        **({"repair": asdict(publication)} if publication else {}),
    )
    return {**header, "admission_digest": admission_digest(header)}


def test_retired_issue_refuses_different_original_attempt(settings):
    journal = reopen(settings)
    original = FixtureRequest.parse(admission_frame(2), settings)
    lease = journal.claim(original, 120)
    journal.prepare_create(lease, settings.resources)
    assert journal.retire_unsent(lease, settings.resources)

    later = FixtureRequest.parse(admission_frame(2, attempt="1"), settings)
    with pytest.raises(BrokerError, match="Issue lease already recorded"):
        reopen(settings).claim(later, 120)
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT job,active,disposition FROM leases").fetchall() == [(original.job_id, 0, "no-sandbox")]
        assert db.execute("SELECT job,ref FROM codex_session").fetchall() == [(original.job_id, original.branch)]


def test_review_result_scope_matches_the_continuous_admission(settings):
    publication, _ = retained(settings, 1)
    for kind in (LocalJobKind.PR_REVIEW_CORRECTION, LocalJobKind.PR_CI_FAILURE):
        frame = admission_frame(1, publication, kind)
        frame["review_correction"] = True
        frame["admission_digest"] = admission_digest(frame)
        if kind is LocalJobKind.PR_REVIEW_CORRECTION:
            assert FixtureRequest.parse(frame, settings).review_correction is True
        else:
            with pytest.raises(BrokerError, match="requires review repair admission"):
                FixtureRequest.parse(frame, settings)


def retained(settings, number):
    journal = reopen(settings)
    request = FixtureRequest.parse(admission_frame(number), settings)
    lease = journal.claim(request, 120)
    lifecycle = Lifecycle()
    service = Broker(settings, None, lifecycle, journal)
    journal.prepare_create(lease, settings.resources)
    asyncio.run(service._reserve_network(lease))
    journal.begin_create(lease, request, settings.resources, durable=True)
    lease = journal.bind(lease, "box-" + lease.label)
    journal.retain_execd_token(lease, f"private-{number}")
    lifecycle.states[lease.label] = "Running"
    asyncio.run(service._closed_bridge_address(lease, "Running", fresh=True))
    journal.complete_session(request, lease, Evidence(lease.sandbox_id, f"thread-{number}", f"turn-{number}"))
    journal.authorize_retention(lease, "ack")
    journal.retire_paused(lease, settings.resources, expected="retain-authorized")
    pub = SessionPublication(REPO, number, request.job_id, request.incarnation, request.revision, number + 100, request.branch, f"{number+10:040x}")
    with pytest.raises(BrokerError):
        journal.bind_session(replace(pub, source="f" * 40))
    journal.bind_session(pub)
    return pub, lease


def proof(pub, head=None):
    return dict(repository=pub.repository, pr=pub.pr, publication_attempt=pub.job, head=head or pub.head, merge="e" * 40)


def test_scoped_repair_race_publication_and_merge_cleanup(settings, monkeypatch):
    first, one = retained(settings, 1)
    second, two = retained(settings, 2)
    journal = reopen(settings)
    with pytest.raises(BrokerError):
        journal.bind_session(replace(first, pr=second.pr))
    with pytest.raises(BrokerError):
        journal.claim(FixtureRequest.parse(admission_frame(1, first, adoption="adoption-2"), settings), 120)
    ready = Barrier(3, timeout=5)

    def claim(request):
        ledger = reopen(settings)
        ready.wait()
        try:
            return ledger.claim(request, 120)
        except BrokerError as exc:
            assert "already recorded" in str(exc)
            return None

    candidates = [FixtureRequest.parse(admission_frame(1, first, kind), settings) for kind in (LocalJobKind.PR_REVIEW_CORRECTION, LocalJobKind.PR_CI_FAILURE)]
    candidates.append(FixtureRequest.parse(admission_frame(2, second), settings))
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(claim, candidates))
    assert results[:2].count(None) == 1 and results[2] is not None
    index = 1 if results[0] is None else 0
    winner, other = results[index], results[2]
    assert set(reopen(settings).active_leases()) == {winner, other}
    with pytest.raises(BrokerError):
        journal.attach_repair(winner, second, journal.available_session(second), settings.resources)
    live, token = journal.attach_repair(winner, first, journal.available_session(first), settings.resources)
    assert token == "private-1" and live.sandbox_id == one.sandbox_id
    lifecycle = Lifecycle()
    lifecycle.states = {one.label: "Paused"}
    service = Broker(settings, None, lifecycle, journal)
    asyncio.run(service._closed_bridge_address(live, "Paused"))
    journal.begin_resume(live, settings.resources)
    journal.confirm_reactivation(live)
    lifecycle.states[one.label] = "Running"
    generation = asyncio.run(service._request_repair_attachment(live))
    with pytest.raises(BrokerError, match="active sandbox lease"):
        journal.consume_session(first, live)
    asyncio.run(service._closed_bridge_address(live, "Running", generation=generation))
    with pytest.raises(BrokerError):
        journal.consume_session(first, other)
    with pytest.raises(BrokerError):
        journal.authorize_merge_cleanup(proof(first))
    prior = reopen(settings).consume_session(first, live)
    assert prior == Evidence(one.sandbox_id, "thread-1", "turn-1")
    with pytest.raises(BrokerError):
        journal.complete_repair(second, Evidence(two.sandbox_id, "thread-2", "new"), live)
    journal.complete_repair(first, Evidence(prior.sandbox, prior.thread, "new"), live)
    journal.authorize_retention(live, "ack")
    journal.retire_paused(live, settings.resources, expected="retain-authorized")
    request = candidates[index]
    receipt = RepairPublication(REPO, first.pr, first.ref, request.job_id, request.incarnation, first.head, "a" * 40)
    with pytest.raises(BrokerError):
        journal.record_repair_publication(replace(receipt, pr=second.pr, ref=second.ref))
    journal.record_repair_publication(receipt)
    reopen(settings).record_repair_publication(receipt)
    with pytest.raises(BrokerError):
        journal.authorize_merge_cleanup(proof(first))
    journal.authorize_merge_cleanup(proof(first, receipt.resulting_head))
    assert journal.active_leases() == [other]
    attached, token = reopen(settings).attach_repair(other, second, journal.available_session(second), settings.resources)
    assert token == "private-2"
    journal.begin_resume(attached, settings.resources)
    journal.confirm_reactivation(attached)
    lifecycle = Lifecycle()
    lifecycle.states = {one.label: "Paused", two.label: "Running"}
    asyncio.run(Broker(settings, None, lifecycle, reopen(settings)).reconcile())
    assert lifecycle.removed == [one.sandbox_id]
    with sqlite3.connect(settings.resources.pool) as db:
        assert db.execute("SELECT * FROM bookings").fetchall() == [(two.label, 2, 6, 0)]
    assert journal.available_session(second).thread == "thread-2"
    with sqlite3.connect(journal.path) as db:
        assert dict(db.execute("SELECT label,execd_token FROM leases WHERE repair_head=''")) == {one.label: "", two.label: "private-2"}
        assert dict(db.execute("SELECT job,used FROM codex_session")) == {first.job: 1, second.job: 0}
    with pytest.raises(BrokerError):
        journal.available_session(first)
    journal.authorize_merge_cleanup(proof(second))
    with pytest.raises(BrokerError):
        journal.claim(FixtureRequest.parse(admission_frame(2, second), settings), 120)
    asyncio.run(Broker(settings, None, lifecycle, reopen(settings)).reconcile())
    assert lifecycle.removed == [one.sandbox_id, two.sandbox_id]
    assert not journal.pending_cleanups()


def test_restart_discovery_unknown_pause_and_missing_attachment_are_scoped(settings, monkeypatch):
    journal = reopen(settings)
    requests = [FixtureRequest.parse(admission_frame(n), settings) for n in (1, 2)]
    lost, known = [journal.claim(request, 120) for request in requests]
    for current in (known, lost):
        journal.prepare_create(current, settings.resources)
        asyncio.run(Broker(settings, None, Lifecycle(), journal)._reserve_network(current))
    journal.begin_create(known, requests[1], settings.resources, durable=True)
    journal.begin_create(lost, requests[0], settings.resources, durable=True)
    known = journal.bind(known, "box-" + known.label)
    journal.authorize_retention(known, "ack")
    lifecycle = Lifecycle()
    lifecycle.states[known.label] = "Running"

    async def lost_create(label):
        assert label == lost.label
        return None

    lifecycle.find = lost_create
    asyncio.run(Broker(settings, None, lifecycle, reopen(settings)).reconcile())
    assert journal.active_leases() == [lost]
    assert lifecycle.states == {known.label: "Paused"}
    with pytest.raises(BrokerError):
        journal.claim(FixtureRequest.parse(admission_frame(1, adoption="other"), settings), 120)
    third, lease = retained(settings, 3)
    fourth, other = retained(settings, 4)
    for pub in (third, fourth):
        journal.authorize_merge_cleanup(proof(pub))
    lifecycle.states.update({lease.label: "Paused", other.label: "Paused"})

    def missing(directory, network, subnet):
        if directory.name == lease.label:
            raise FileNotFoundError
        return bridge.load_attachment(directory, network, subnet)

    monkeypatch.setattr(broker, "load_attachment", missing)
    asyncio.run(Broker(settings, None, lifecycle, reopen(settings)).reconcile())
    assert lifecycle.removed == [other.sandbox_id]
    assert journal.pending_cleanups() == [(lease.sandbox_id, lease.label, "pending")]
    assert journal.active_leases() == [lost]
    with pytest.raises(BrokerError):
        LeaseJournal(journal.path, "test-service", settings.resources)
    with pytest.raises(BrokerError):
        LeaseJournal(journal.path, "changed", settings.resources, continuous=True)


@pytest.mark.parametrize("bad", ["repository", "issue_number", "image", "source_commit", "work_branch", "adoption", "provider", "execution", "kind", "pair", "job_id", "review", "admission_digest", "receipt", "network", "subnet", "broker", "members"])
def test_invalid_assignment_fails_before_claim(settings, bad):
    frame = admission_frame(1)
    if bad == "receipt":
        settings = replace(settings, closed_bridge_receipts=None)
    elif bad in frame["admission"]:
        value = {"provider": "codex", "kind": "pr_review_correction", "adoption": "changed"}.get(bad, "")
        frame["admission"][bad] = value
        frame["admission_digest"] = admission_digest(frame)
    else:
        frame[bad] = {"repository": "elsewhere/other", "source_commit": "b" * 40, "issue_number": 2, "work_branch": "issue-2-attempt-0", "job_id": "b" * 64}.get(bad, "invalid")
    if bad not in ("source_commit", "admission_digest"):
        frame["admission_digest"] = admission_digest(frame)
    with pytest.raises((BrokerError, ValueError)):
        FixtureRequest.parse(frame, settings)


@pytest.mark.parametrize("fault", ["moved", "unavailable", "adoption"])
def test_issue_send_revalidates_after_pack(settings, monkeypatch, tmp_path, fault):
    from auto_coder import managed_implementation_handoff, opensandbox_issue

    route = continuous_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(_Broker, "issue_eligible", lambda *_: BrokerIssueScope(True, continuous=True))
    job_id = route.admit()
    export = opensandbox_issue._source_pack
    calls = []

    def pack(*args, **kwargs):
        size = export(*args, **kwargs)
        calls.append(size)
        if fault == "adoption":
            monkeypatch.setattr(managed_implementation_handoff, "current_job_contract", lambda *_: refusal())
        return size

    def refusal():
        raise RuntimeError("controlled authority unavailable")

    route.github.get_branch_tip_sha_strict.side_effect = lambda *_: refusal() if fault == "unavailable" else route.main
    monkeypatch.setattr(opensandbox_issue, "_source_pack", pack)
    with patch.object(opensandbox_issue._Broker, "execute") as send:
        job = route.run(job_id)
        send.assert_not_called()
    assert job.invocation_outcome == InvocationOutcome.FAILED and job.provider_entered
    assert len(calls) == 1 and calls[0] > 0
    assert route.github.get_branch_tip_sha_strict.call_count == (0 if fault == "adoption" else 1)
    assert not route.creates and not route.prompts and not route.pushes


def test_continuous_option_requires_retained_operator_route_and_no_pins(settings, monkeypatch):
    import sys

    common = [
        "broker",
        "--socket",
        "/run/test",
        "--socket-gid",
        "1001",
        "--worker-uid",
        "1001",
        "--state-dir",
        "/state",
        "--opensandbox-origin",
        "http://127.0.0.1:8090",
        "--api-key-file",
        "/unused",
        "--repository",
        REPO,
        "--image",
        IMAGE,
        "--codex",
        "/unused",
        "--codex-home",
        "/unused",
        "--model",
        "fixture",
        "--test-case",
        "tests/a",
        "--retain-failed-sandboxes",
        "--resource-pool",
        str(settings.resources.pool),
        "--sandbox-cpu",
        "2",
        "--sandbox-memory-gib",
        "6",
    ]
    retained_options = ["--retain-codex-session", "--repair-test-case", "tests/b"]
    bridge = ["--closed-bridge-receipts", "/operator", "--closed-bridge-broker", settings.closed_bridge_broker]
    options = ["--continuous", *retained_options, *bridge]
    monkeypatch.setattr(sys, "argv", common + options)
    parsed = broker._settings()
    assert parsed.continuous and not parsed.issue and not parsed.revision
    for invalid in (options[:-2], options + ["--closed-bridge-network", "a" * 64, "--closed-bridge-subnet", "10.2.0.0/24"], options + ["--issue", "1"], options + ["--revision", "b" * 40], ["--continuous", *bridge], ["--continuous", *retained_options], retained_options + bridge):
        monkeypatch.setattr(sys, "argv", common + invalid)
        with pytest.raises(SystemExit) as exc:
            broker._settings()
        assert exc.value.code == 2

    stock = ["--test-script", "scripts/test.sh", "--image-test-setup", "--stock-runtime-image", IMAGE, "--stock-context-digest", "sha256:" + "b" * 64]
    for incomplete in (stock[:-2], stock[:2] + stock[3:], stock[:3] + stock[5:]):
        monkeypatch.setattr(sys, "argv", common + options + incomplete)
        with pytest.raises(SystemExit) as exc:
            broker._settings()
        assert exc.value.code == 2

    common[common.index(REPO)] = broker.OUTLINER
    monkeypatch.setattr(sys, "argv", common + options + stock)
    prepared = replace(broker._settings(), state=settings.state)
    assert prepared.continuous and (prepared.stock_runtime_image, prepared.stock_context_digest) == (IMAGE, stock[-1])
    assert "/opt/auto-coder/prepare-tests" in broker._test_profile_prompt("task", prepared, {"scripts/test.sh"})
    reopen(prepared)
    for drift in (replace(prepared, stock_runtime_image=IMAGE[:-1] + "c"), replace(prepared, stock_context_digest="sha256:" + "c" * 64), replace(prepared, stock_runtime_image="", stock_context_digest="")):
        with pytest.raises(BrokerError, match="another fixture or lifecycle endpoint"):
            reopen(drift)


@pytest.mark.parametrize("network_reserved", [False, True])
def test_restart_before_create_or_attachment_keeps_no_replay_and_unspent_original(settings, network_reserved):
    pub, first = retained(settings, 1)
    journal = reopen(settings)
    request = FixtureRequest.parse(admission_frame(1, pub), settings)
    repair = journal.claim(request, 120)
    next_job = FixtureRequest.parse(admission_frame(2), settings)
    fresh = journal.claim(next_job, 120)
    with pytest.raises(BrokerError):
        journal.begin_create(repair, request, settings.resources, durable=True)
    lifecycle = Lifecycle()
    if network_reserved:
        journal.prepare_create(fresh, settings.resources)
        asyncio.run(Broker(settings, None, lifecycle, journal)._reserve_network(fresh))
        assert journal.active_disposition(fresh) == "reserved"
        with sqlite3.connect(settings.resources.pool) as db:
            assert set(db.execute("SELECT * FROM bookings")) == {(first.label, 2, 6, 0), (fresh.label, 2, 6, 1)}
    asyncio.run(Broker(settings, None, lifecycle, reopen(settings)).reconcile())
    assert not journal.active_leases() and lifecycle.states == {}
    with sqlite3.connect(settings.resources.pool) as db:
        assert db.execute("SELECT * FROM bookings").fetchall() == [(first.label, 2, 6, 0)]
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT label FROM assignment_networks WHERE label=?", (fresh.label,)).fetchall() == ([(fresh.label,)] if network_reserved else [])
        assert db.execute("SELECT lease FROM network_phases WHERE lease=?", (fresh.label,)).fetchall() == []
    with pytest.raises(BrokerError):
        journal.begin_create(fresh, next_job, settings.resources, durable=True)
    with pytest.raises(BrokerError):
        journal.claim(request, 120)
    assert journal.available_session(pub) == Evidence(first.sandbox_id, "thread-1", "turn-1")


@pytest.mark.parametrize("wrong", ["", "producer", "prior_generation", "foreign_lease", "prior_phase"])
def test_continuous_repair_requires_original_operator_directory_and_generation(settings, monkeypatch, wrong, host):
    from io import BytesIO

    settings = replace(settings, controller_version="codex-cli 0.179.0")
    first, one = retained(settings, 1)
    second, two = retained(settings, 2)
    settings = replace(settings, controller_version="codex-cli 0.180.0")
    journal = reopen(settings)
    lifecycle = Lifecycle()
    lifecycle.states = {one.label: "Paused", two.label: "Paused"}
    service = Broker(settings, None, lifecycle, journal)
    request = FixtureRequest.parse(admission_frame(2, second), settings)
    observed = []

    async def resume(identifier, image, label):
        assert (identifier, image, label) == (two.sandbox_id, IMAGE, two.label)
        lifecycle.states[label] = "Running"

    def phase(directory, original, digest, repair, generation):
        assert directory == settings.closed_bridge_receipts / two.label
        assert (original["sandbox"], original["label"], digest) == (two.sandbox_id, two.label, sha(original))
        log = json.loads((settings.state / two.label / "closed-bridge-repair-request.jsonl").read_text())
        assert (log["repair_lease"], log["repair_generation"]) == (repair, generation)
        if wrong == "producer":
            raise BrokerError("Controlled producer refusal")
        return bridge.load_repair_attachment(directory, original, digest, repair, generation)

    async def authenticated(_execd):
        observed.append("authenticated")

    async def implement(_execd, _port, current, lease, spool, pack, progress, **kwargs):
        assert lease.lifecycle_label == two.label and current == request
        assert progress.prior == journal.consume_session(second, lease) == Evidence(two.sandbox_id, "thread-2", "turn-2")
        progress.native = Evidence(two.sandbox_id, "thread-2", "next")
        progress.output = "ACTION_SUMMARY: Repaired the second assignment"
        observed.append("turn")

    async def handoff(frame):
        assert frame["admission_digest"] == request.digest
        assert frame["output"] == "ACTION_SUMMARY: Repaired the second assignment"
        return "ack"

    def alter(label, name, data):
        if name.startswith("topology-") and data["state"] == "Running" and data["lease"] != label:
            if wrong == "prior_generation":
                data["generation"] = label
            elif wrong == "foreign_lease":
                data["lease"] = one.label
            elif wrong == "prior_phase":
                data["phase_sha256"] = data["attachment_sha256"]
        return data

    host.change = alter
    lifecycle.resume = resume
    monkeypatch.setattr(broker, "load_repair_attachment", phase)
    monkeypatch.setattr(broker.Execd, "require_auth", authenticated)
    monkeypatch.setattr(service, "_implement", implement)
    result = asyncio.run(service._run(request, BytesIO(), BytesIO(), handoff))
    assert lifecycle.states == {one.label: "Paused", two.label: "Paused"} and not journal.active_leases()
    assert journal.available_session(first).thread == "thread-1"
    if wrong:
        assert result["status"] == "failed" and observed == []
        assert journal.available_session(second).thread == "thread-2"
    else:
        assert result["status"] == "completed" and observed == ["authenticated", "turn"]
        with pytest.raises(BrokerError):
            journal.available_session(second)


def test_sweep_rechecks_stale_snapshot_before_touching_another_assignment(settings, monkeypatch):
    journal = reopen(settings)
    request = FixtureRequest.parse(admission_frame(1), settings)
    stale = journal.claim(request, 120)
    journal.prepare_create(stale, settings.resources)
    asyncio.run(Broker(settings, None, Lifecycle(), journal)._reserve_network(stale))
    journal.begin_create(stale, request, settings.resources, durable=True)
    stale = journal.bind(stale, "box-" + stale.label)
    journal.retire_paused(stale, settings.resources, expected="pending")
    lifecycle = Lifecycle()
    lifecycle.states[stale.label] = "Running"
    monkeypatch.setattr(journal, "active_leases", lambda: [stale])
    asyncio.run(Broker(settings, None, lifecycle, journal).reconcile())
    assert lifecycle.states == {stale.label: "Running"}
    assert not reopen(settings).active_leases()


def test_new_assignment_cannot_bind_retained_sibling_or_recover_without_ack(settings):
    original, sibling = retained(settings, 1)
    journal = reopen(settings)
    next_job = FixtureRequest.parse(admission_frame(2), settings)
    fresh = journal.claim(next_job, 120)
    with pytest.raises(BrokerError, match="lease changed"):
        journal.bind(fresh, "premature")
    journal.prepare_create(fresh, settings.resources)
    asyncio.run(Broker(settings, None, Lifecycle(), journal)._reserve_network(fresh))
    journal.begin_create(fresh, next_job, settings.resources, durable=True)
    with pytest.raises(BrokerError, match="already bound"):
        journal.bind(fresh, sibling.sandbox_id)
    bound = journal.bind(fresh, "box-" + fresh.label)
    journal.authorize_retention(bound, "")
    restarted = reopen(settings)
    assert not restarted.retention_authorized(bound)
    lifecycle = Lifecycle()
    lifecycle.states[bound.label] = "Running"
    asyncio.run(Broker(settings, None, lifecycle, restarted).reconcile())
    assert lifecycle.states == {bound.label: "Paused"}
    with sqlite3.connect(restarted.path) as db:
        assert db.execute("SELECT active,disposition FROM leases WHERE label=?", (bound.label,)).fetchone() == (0, "retained")
    assert restarted.available_session(original) == Evidence(sibling.sandbox_id, "thread-1", "turn-1")


def test_controller_upgrade_preserves_cleanup_admission_and_turn_checks(settings, monkeypatch):
    from io import BytesIO

    from tests.test_opensandbox_broker import identity, snapshot_wire

    original = replace(settings, controller_version="codex-cli 0.179.0")
    first, one = retained(original, 1)
    second, two = retained(original, 2)
    reopen(original).authorize_merge_cleanup(proof(first))
    upgraded = replace(original, controller_version="codex-cli 0.180.0")
    for incompatible in (replace(upgraded, image=IMAGE[:-1] + "b"), replace(upgraded, worker_uid=9999), replace(upgraded, model="different"), replace(upgraded, repair_test_case="other")):
        with pytest.raises(BrokerError, match="another fixture or lifecycle endpoint"):
            reopen(incompatible)

    journal = reopen(upgraded)
    lifecycle = Lifecycle()
    lifecycle.states = {one.label: "Paused", two.label: "Paused"}
    service = Broker(upgraded, None, lifecycle, journal)
    asyncio.run(service.reconcile())
    assert lifecycle.removed == [one.sandbox_id]
    assert not journal.pending_cleanups()
    prior = journal.available_session(second)
    assert prior == Evidence(two.sandbox_id, "thread-2", "turn-2")
    fresh = journal.claim(FixtureRequest.parse(admission_frame(3), upgraded), 120)
    assert fresh.issue == 3
    request = FixtureRequest.parse(admission_frame(2, second), upgraded)
    active, _ = journal.attach_repair(journal.claim(request, 120), second, prior, settings.resources)
    journal.begin_resume(active, settings.resources)
    journal.confirm_reactivation(active)

    class Executor:
        async def command(self, argv, **kwargs):
            if argv[-4] == "resources":
                return "[200000,100000,6442450944,0,0]"
            if argv[-1] == "--version":
                return original.controller_version
            if argv[-4] == "codex-distribution":
                return json.dumps("/opt/bin/codex")
            assert argv[-4] in {"verify-instance", "init"}

        async def upload_source(self, path, stream):
            assert path.endswith("/source.pack")

        async def snapshot(self, argv, feed, *, uid):
            assert argv[-4] == "prepare"
            feed(snapshot_wire({name: identity(b"protected") for name in ("scripts/test.sh", "tests/a", "tests/b")}))

    with pytest.raises(BrokerError, match="executor release differs"):
        asyncio.run(service._implement(Executor(), 40000, request, active, BytesIO(), BytesIO(), broker.ExecutionProgress(prior=prior)))
    assert reopen(upgraded).available_session(second) == prior


@pytest.mark.parametrize("fault", ["scope_sha256", "incarnation", "job", "admission_digest", "broker", "label", "network", "registration_sha256", "overlap", "public", "broker_ip"])
def test_foreign_reservation_refused_before_creation(settings, host, fault):
    from io import BytesIO

    first, one = retained(settings, 1)
    journal = reopen(settings)
    lifecycle = Lifecycle()
    service = Broker(settings, None, lifecycle, journal)
    original, _ = host.read(settings.closed_bridge_receipts / one.label, "network.json")

    def alter(label, name, data):
        assert name == "network.json" and label != one.label
        if fault == "overlap":
            return dict(data, subnet="10.0.0.0/22")
        if fault == "public":
            return dict(data, subnet="192.0.2.0/24", broker_ip="192.0.2.1")
        if fault == "broker":
            return dict(data, broker="f" * 64)
        return {**data, fault: original[fault] if fault != "scope_sha256" else "a" * 64}

    host.change = alter
    request = FixtureRequest.parse(admission_frame(2), settings)
    result = asyncio.run(service._run(request, BytesIO(), BytesIO()))
    assert result["status"] == "failed" and lifecycle.states == {}
    assert not journal.active_leases()
    assert journal.available_session(first).sandbox == one.sandbox_id
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT label FROM assignment_networks").fetchall() == [(one.label,)]
        assert db.execute("SELECT disposition FROM leases WHERE job=?", (request.job_id,)).fetchone() == ("no-sandbox",)


@pytest.mark.parametrize("fault", ["third_peer", "wrong_broker", "wrong_ip", "network", "subnet", "sandbox", "lease", "generation", "state", "admission_digest", "network_sha256", "attachment_sha256", "phase_sha256", "outside", "same_ip", "renamed_network"])
def test_running_topology_failure_contains_before_data_plane(settings, host, monkeypatch, fault):
    from io import BytesIO
    from unittest.mock import AsyncMock

    def alter(label, name, data):
        if name == "attachment.json":
            if fault == "outside":
                return dict(data, ip="10.0.2.2")
            if fault == "same_ip":
                return dict(data, ip="10.0.1.1")
            if fault == "renamed_network":
                return dict(data, network="d" * 64)
        if name.startswith("topology-"):
            peers = data["members"]
            if fault == "third_peer":
                peers["d" * 64] = "10.0.1.3"
            elif fault == "wrong_broker":
                peers["e" * 64] = peers.pop(settings.closed_bridge_broker)
            elif fault == "wrong_ip":
                peers[settings.closed_bridge_broker] = "10.0.1.4"
            else:
                data[fault] = "foreign"
        return data

    host.change = alter
    lifecycle = Lifecycle()
    service = Broker(settings, None, lifecycle, reopen(settings))
    probe = AsyncMock()
    monkeypatch.setattr(broker.Execd, "require_auth", probe)
    result = asyncio.run(service._run(FixtureRequest.parse(admission_frame(1), settings), BytesIO(), BytesIO()))
    assert result["status"] == "failed"
    probe.assert_not_awaited()
    assert list(lifecycle.states.values()) == ["Paused"]
    with sqlite3.connect(service.journal.path) as db:
        assert db.execute("SELECT digest FROM network_phases").fetchall() == [(None,)]
        assert db.execute("SELECT count(*) FROM closed_bridge").fetchone() == (0,)


@pytest.mark.parametrize("fault", ["swapped", "rewritten", "lost_pin", "extra_peer", "stale_nonce", "changed_topology", "foreign_state"])
def test_paused_cleanup_rechecks_original_network_and_current_peers_after_restart(settings, host, fault):
    first, one = retained(settings, 1)
    second, two = retained(settings, 2)
    journal = reopen(settings)
    for publication in (first, second):
        journal.authorize_merge_cleanup(proof(publication))
    if fault == "lost_pin":
        with sqlite3.connect(journal.path) as db:
            db.execute("DELETE FROM assignment_networks WHERE label=?", (one.label,))
    foreign, _ = host.read(settings.closed_bridge_receipts / two.label, "network.json")

    def alter(label, name, data):
        if label != one.label:
            return data
        if name == "network.json":
            if fault == "swapped":
                return foreign
            if fault == "rewritten":
                data["registration_sha256"] = "f" * 64
        elif name == f"topology-{one.label}.json":
            if fault == "changed_topology":
                data["generation"] = two.label
        elif name.startswith("topology-"):
            if fault == "extra_peer":
                data["members"][sha("peer-" + two.label)] = "10.0.1.3"
            elif fault == "stale_nonce":
                data["generation"] = one.label
            elif fault == "foreign_state":
                data["state"] = "Running"
        return data

    host.change = alter
    lifecycle = Lifecycle()
    lifecycle.states = {one.label: "Paused", two.label: "Paused"}
    asyncio.run(Broker(settings, None, lifecycle, reopen(settings)).reconcile())
    assert lifecycle.removed == [two.sandbox_id]
    assert reopen(settings).pending_cleanups() == [(one.sandbox_id, one.label, "pending")]


def test_unprotected_reservation_and_duplicate_proofs_are_refused(tmp_path):
    # A directory controlled by the worker cannot supply host authority.
    with pytest.raises(BrokerError, match="operator controlled"):
        networks.load_network(tmp_path, {})
    with pytest.raises(BrokerError, match="Duplicate"):
        bridge._unique_fields([("peer", "first"), ("peer", "second")])


def test_paused_repair_refuses_foreign_topology_without_resume_and_recovers_unsent_check(settings, host):
    from io import BytesIO
    from unittest.mock import AsyncMock

    publication, one = retained(settings, 1)
    lifecycle = Lifecycle()
    lifecycle.states = {one.label: "Paused"}
    lifecycle.resume = AsyncMock()
    journal = reopen(settings)
    request = FixtureRequest.parse(admission_frame(1, publication), settings)

    def alter(label, name, data):
        if data.get("state") == "Paused":
            data["members"]["f" * 64] = "10.0.1.3"
        return data

    host.change = alter
    result = asyncio.run(Broker(settings, None, lifecycle, journal)._run(request, BytesIO(), BytesIO()))
    assert result["status"] == "failed"
    lifecycle.resume.assert_not_awaited()
    assert not journal.active_leases()
    prior = journal.available_session(publication)
    assert prior == Evidence(one.sandbox_id, "thread-1", "turn-1")
    other = FixtureRequest.parse(admission_frame(1, publication, LocalJobKind.PR_REVIEW_CORRECTION), settings)
    attached, _ = journal.attach_repair(journal.claim(other, 120), publication, prior, settings.resources)
    assert journal.active_disposition(attached) == "resume-check"
    with sqlite3.connect(settings.resources.pool) as db:
        assert db.execute("SELECT * FROM bookings").fetchall() == [(one.label, 2, 6, 1)]
    asyncio.run(Broker(settings, None, lifecycle, reopen(settings)).reconcile())
    with sqlite3.connect(settings.resources.pool) as db:
        assert db.execute("SELECT * FROM bookings").fetchall() == [(one.label, 2, 6, 0)]
    assert not journal.active_leases()
    assert journal.available_session(publication) == prior
    lifecycle.resume.assert_not_awaited()


def test_concurrent_overlapping_network_claims_have_one_winner(settings, host):
    requests = [FixtureRequest.parse(admission_frame(n), settings) for n in (1, 2)]
    journal = reopen(settings)
    leases = [journal.claim(request, 120) for request in requests]
    host.change = lambda label, name, data: dict(data, subnet="10.0.0.0/16")
    ready = Barrier(2, timeout=5)

    def reserve(lease):
        service = Broker(settings, None, Lifecycle(), reopen(settings))
        ready.wait()
        try:
            journal.prepare_create(lease, settings.resources)
            asyncio.run(service._reserve_network(lease))
        except BrokerError as error:
            assert "Overlapping" in str(error)
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(reserve, leases))
    assert sorted(results) == [False, True]
    restarted = reopen(settings)
    with pytest.raises(BrokerError, match="Missing original allocation"):
        restarted.begin_create(leases[results.index(False)], requests[results.index(False)], settings.resources, durable=True)
    restarted.begin_create(leases[results.index(True)], requests[results.index(True)], settings.resources, durable=True)
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT label FROM assignment_networks").fetchall() == [(leases[results.index(True)].label,)]


def test_continuous_budget_cancellation_and_paused_memory(settings, monkeypatch, host):
    from io import BytesIO

    # Two retained and two running siblings fill the entire shared 24 GiB.
    paused = {retained(settings, n)[1].label for n in (1, 2)}
    lifecycle = Lifecycle()
    journal = reopen(settings)
    service = Broker(settings, None, lifecycle, journal)
    samples = []
    started = asyncio.Event()

    def bookings():
        with sqlite3.connect(settings.resources.pool) as db:
            return set(db.execute("SELECT * FROM bookings"))

    async def authenticated(execd):
        pass

    async def command(execd, argv, *, uid, limit, seconds):
        assert uid == 0 and argv[-4:-2] == ["resources", "/"]
        samples.append(argv[-2])
        return "[200000,100000,6442450944,7,3]"

    async def work(execd, port, request, lease, spool, pack, progress, **kwargs):
        assert await kwargs["authorize_executor"]() == kwargs["executor_host"]
        progress.stage = "model"
        if len(samples) == 2:
            started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(broker.Execd, "require_auth", authenticated)
    monkeypatch.setattr(broker.Execd, "command", command)
    monkeypatch.setattr(service, "_workload", work)

    async def execute(n):
        return await service._run(FixtureRequest.parse(admission_frame(n), settings), BytesIO(), BytesIO())

    async def run():
        async with asyncio.timeout(10):
            tasks = [asyncio.create_task(execute(n)) for n in (3, 4)]
            await started.wait()
            assert bookings() == {(label, 2, 6, 0) for label in paused} | {(label, 2, 6, 1) for label in lifecycle.states}
            assert (await execute(5))["status"] == "failed"
            for task in tasks:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert (await execute(6))["status"] == "failed"

    asyncio.run(run())
    assert sorted(samples) == [f"{n:040x}" for n in (3, 4)]
    assert len(lifecycle.states) == 2 and set(lifecycle.states.values()) == {"Paused"}
    assert set(host.networks) == paused | lifecycle.states.keys()
    assert bookings() == {(label, 2, 6, 0) for label in host.networks}
    restarted = reopen(settings)
    assert restarted.active_leases() == []
    assert restarted.scope.startswith("continuous-v2:")
    with sqlite3.connect(restarted.path) as db:
        leases = dict(db.execute("SELECT issue,label FROM leases"))
        assert set(db.execute("SELECT label FROM assignment_networks")) == {(label,) for label in host.networks}
    for n in (3, 4, 5, 6):
        label = leases[n]
        evidence = [json.loads(line) for line in (settings.state / f"{label}.jsonl").read_text().splitlines()]
        if n in (3, 4):
            network = json.loads((settings.state / label / "network-request.jsonl").read_text())
            assert network["scope_sha256"] == hashlib.sha256(restarted.scope.encode()).hexdigest()
            assert evidence[-2:] == [
                {"type": "cgroup_unavailable", "phase": "after", "reason": "cancelled"},
                {"type": "terminal", "outcome": "interrupted", "stage": "model", "deleted": False},
            ]
        else:
            assert not (settings.state / label).exists()
            assert evidence[-1]["outcome"] == "resource_unavailable"
            assert evidence[-1]["reason"] == f"Sandbox budget exhausted (requested total CPU={6 if n == 5 else 2}, memory_gib=30)"
    for change in (dict(cpu=1), dict(memory_gib=5), dict(pool=settings.state / "other.sqlite")):
        with pytest.raises(BrokerError, match="another fixture or lifecycle endpoint"):
            reopen(replace(settings, resources=replace(settings.resources, **change)))


def test_two_assignments_keep_independent_repair_ordinals_across_restart(settings):
    owners = [retained(settings, number) for number in (1, 2)]
    history = {pub.issue: [] for pub, _ in owners}
    lifecycle = Lifecycle()
    for ordinal in (1, 2):
        for pub, original in owners:
            journal = reopen(settings)
            previous = history[pub.issue]
            header = admission_frame(pub.issue, pub)
            if previous:
                header.update(source_commit=previous[-1].resulting_head, repair_history=[asdict(item) for item in previous])
                header["admission_digest"] = admission_digest(header)
            request = FixtureRequest.parse(header, settings)
            lease = journal.claim(request, 120)
            prior = journal.available_session(pub)
            assert prior.thread == f"thread-{pub.issue}" and len(prior.history) == ordinal
            live, token = journal.attach_repair(lease, pub, prior, settings.resources)
            assert token == f"private-{pub.issue}" and live.lifecycle_label == original.label
            service = Broker(settings, None, lifecycle, journal)
            lifecycle.states[original.label] = "Paused"
            asyncio.run(service._closed_bridge_address(live, "Paused"))
            journal.begin_resume(live, settings.resources)
            journal.confirm_reactivation(live)
            lifecycle.states[original.label] = "Running"
            phase = asyncio.run(service._request_repair_attachment(live))
            asyncio.run(service._closed_bridge_address(live, "Running", generation=phase))
            assert reopen(settings).consume_session(pub, live) == prior
            journal.complete_repair(pub, Evidence(original.sandbox_id, prior.thread, f"repair-{ordinal}-{pub.issue}"), live)
            journal.authorize_retention(live, "ack")
            journal.retire_paused(live, settings.resources, expected="retain-authorized")
            receipt = RepairPublication(REPO, pub.pr, pub.ref, request.job_id, request.incarnation, request.repair.head, f"{ordinal * 100 + pub.issue:040x}")
            reopen(settings).record_repair_publication(receipt)
            previous.append(receipt)
            if ordinal == 1 and pub.issue == 1:
                clean_first = RepairPublication(REPO, pub.pr, pub.ref, "a" * 64, str(uuid4()), receipt.resulting_head, "d" * 40)
                journal.record_clean_merge_publication(clean_first)

    first, original = owners[0]
    second, sibling = owners[1]
    frame = admission_frame(first.issue, first)
    frame.update(merge_tree="a" * 40)
    frame["admission_digest"] = admission_digest(frame)
    with pytest.raises(ValueError, match="Invalid repair admission"):
        FixtureRequest.parse(frame, settings)

    first_head = history[first.issue][-1].resulting_head
    second_head = history[second.issue][-1].resulting_head
    clean = RepairPublication(REPO, first.pr, first.ref, "b" * 64, str(uuid4()), first_head, "e" * 40)

    async def publish_clean():
        client = _Broker(str(settings.socket_path), settings.worker_uid, settings.image)
        service = Broker(settings, None, None, reopen(settings))
        async with await asyncio.start_unix_server(service.connection, settings.socket_path):
            await asyncio.to_thread(client.record_clean_merge_publication, clean)
            await asyncio.to_thread(client.record_clean_merge_publication, clean)

    asyncio.run(publish_clean())
    restarted = reopen(settings)
    assert restarted.available_session(first).history == ("turn-1", "repair-1-1", "repair-2-1")
    assert restarted.available_session(second).history == ("turn-2", "repair-1-2", "repair-2-2")
    for owner, wrong_head in [(first, clean_first.resulting_head), (first, first_head), (second, clean.resulting_head)]:
        with pytest.raises(BrokerError, match="observed head"):
            restarted.authorize_merge_cleanup(proof(owner, wrong_head))
    assert restarted.pending_cleanups() == []
    restarted.authorize_merge_cleanup(proof(first, clean.resulting_head))
    restarted.authorize_merge_cleanup(proof(second, second_head))
    restarted = reopen(settings)
    restarted.record_clean_merge_publication(clean)
    assert set(restarted.pending_cleanups()) == {(original.sandbox_id, original.label, "pending"), (sibling.sandbox_id, sibling.label, "pending")}
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT generation,count(*) FROM leases GROUP BY generation ORDER BY generation").fetchall() == [(0, 2), (1, 2), (2, 2)]


@pytest.mark.parametrize("fault", ["missing", "monotonic", "replaced", "future", "pin-race", "clock-rollback", "lost-create", "lost-discovered"])
def test_network_request_expiry_stops_only_before_send(settings, host, monkeypatch, fault):
    from io import BytesIO
    from types import SimpleNamespace

    # A second retained assignment must survive the entire failure path.
    publication, sibling = retained(settings, 1)
    request = FixtureRequest.parse(admission_frame(2), settings)
    assert settings.job_seconds == 7200
    journal = reopen(settings)
    lifecycle = Lifecycle()
    service = Broker(settings, None, lifecycle, journal)
    clock = SimpleNamespace(time=time.time, time_ns=time.time_ns, monotonic_ns=time.monotonic_ns)
    monkeypatch.setattr(broker, "time", clock)
    reads, creates, discovery = [], [], []
    lost = fault.startswith("lost-")

    def observe(directory, name):
        assert name == "network.json" and not reads
        label = directory.name
        reads.append(label)
        path = settings.state / label / "network-request.jsonl"
        stamp = path.stat().st_mtime_ns
        with sqlite3.connect(settings.resources.pool) as db:
            assert set(db.execute("SELECT * FROM bookings")) == {(label, 2, 6, 1), (sibling.label, 2, 6, 0)}
        if fault == "replaced":
            old = path.rename(path.with_suffix(".spent"))
            path.write_bytes(old.read_bytes())
        elif fault == "monotonic":
            clock.monotonic_ns = lambda: time.monotonic_ns() + 121_000_000_000
        elif fault == "future":
            clock.time_ns = lambda: stamp - 1
        elif fault == "clock-rollback":
            clock.time_ns = lambda: stamp
            clock.monotonic_ns = lambda: time.monotonic_ns() + 121_000_000_000
        else:
            # The host accepts exactly 120s. A valid pin can race expiry.
            clock.time_ns = lambda: stamp + 120_000_000_000 + int(not lost)
        if lost or fault == "pin-race":
            return host.read(directory, name)
        raise FileNotFoundError

    async def unknown(image, label, verifier, timeout, resources):
        assert lost and creates == [] and reads == [label]
        creates.append(label)
        clock.time_ns = lambda: time.time_ns() + 121_000_000_000
        if fault == "lost-discovered":
            lifecycle.states[label] = "Running"
        raise TimeoutError

    async def find(label):
        discovery.append(label)
        return "box-" + label if label in lifecycle.states else None

    monkeypatch.setattr(networks, "_read_receipt", observe)
    monkeypatch.setattr(lifecycle, "create", unknown)
    monkeypatch.setattr(lifecycle, "find", find, raising=False)

    async def run():
        async with asyncio.timeout(5):
            return await service._run(request, BytesIO(), BytesIO())

    result = asyncio.run(run())
    assert result["status"] == "failed" and result["turn_completed"] is False
    (label,) = reads
    assert creates == discovery == ([label] if lost else [])
    assert not lifecycle.removed
    assert lifecycle.states == ({label: "Paused"} if fault == "lost-discovered" else {})
    expected = "failed" if fault == "replaced" else "timeout"
    terminal = json.loads((settings.state / (label + ".jsonl")).read_text().splitlines()[-1])
    assert terminal == dict(type="terminal", outcome=expected, stage="network-reservation", deleted=False)
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT count(*) FROM assignment_networks WHERE label=?", (label,)).fetchone() == (int(lost or fault == "pin-race"),)
        assert db.execute("SELECT count(*) FROM network_phases WHERE lease=?", (label,)).fetchone() == (int(lost),)
        state = db.execute("SELECT active,disposition,sandbox_id FROM leases WHERE label=?", (label,)).fetchone()
        assert state == {"lost-create": (1, "pending", ""), "lost-discovered": (0, "retained", "box-" + label)}.get(fault, (0, "no-sandbox", ""))
        assert db.execute("SELECT thread,turn,publication FROM codex_session WHERE job=?", (request.job_id,)).fetchone() == ("", "", "")
    with sqlite3.connect(settings.resources.pool) as db:
        bookings = {(sibling.label, 2, 6, 0)}
        if lost:
            bookings.add((label, 2, 6, int(fault == "lost-create")))
        assert set(db.execute("SELECT * FROM bookings")) == bookings
    restarted = reopen(settings)
    assert restarted.available_session(publication).sandbox == sibling.sandbox_id
    with pytest.raises(BrokerError, match="already recorded"):
        restarted.claim(request, settings.job_seconds)
