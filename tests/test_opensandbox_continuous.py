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
