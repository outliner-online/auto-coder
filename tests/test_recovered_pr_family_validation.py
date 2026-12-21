"""Native read accounting at ordinary recovered-PR processing admission."""

import copy
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder import recovered_family_validation as family_phase
from auto_coder.automation_config import AutomationConfig
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.execution_trace import EventKind, get_trace_collector
from auto_coder.github_request_governor import GitHubRequestGovernor
from auto_coder.implementation_slots import ImplementationOwner
from auto_coder.local_job_handoff import LocalJobStore
from auto_coder.managed_family import ManagedFamilyAuthority
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_request_outcome import DiagnosticTransport, configure_github_request_boundary
from tests import issue_execution_support
from tests import test_cloud_pr_followup as ordinary_cloud
from tests import test_issue_publication_recovery as recovery_support
from tests import test_issue_publication_recovery_ingress as ingress_support
from tests.ci_observation_fakes import authoritative_ci_status
from tests.pr_automation_fakes import install_pr_history
from tests.test_managed_family import FamilyNative

recovery_case = recovery_support.recovery_case
publication_ingress = ingress_support.publication_ingress
CHILDREN = (41, 42, 43, 44, 45)
PAIR = ResolvedSpecificationPair(ResolvedRepositoryIdentity("owner/repo", 1, "main"), ResolvedRepositoryIdentity("owner/spec", 2, "planning"), "owner/spec")


@dataclass
class ReadMeter:
    adapters: Counter = field(default_factory=Counter)
    wire: Counter = field(default_factory=Counter)
    other: Counter = field(default_factory=Counter)
    budget: int = 100000
    native: object = None
    events: list = field(default_factory=list)
    effects: Counter = field(default_factory=Counter)
    clock: float = field(default_factory=time.time)
    fault: object = None

    def request(self, request):
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer fixture-controller-issue-read"
        self.clock += 1.0  # Isolate primary quota from the independent rolling-window policy.
        self.wire[request.url.path] += 1
        if self.fault is not None:
            response = self.fault(request)
            if response is not None:
                return response
        parts = request.url.path.split("/")
        number = int(parts[5])
        relation = parts[6] if len(parts) > 6 else "issue"
        native = self.native
        status = 200
        if relation == "issue":
            payload = native.issues[number]
        elif relation == "parent":
            parent = native.parents[number]
            payload = native._link(parent) if parent is not None else {"message": "Not Found"}
            status = 200 if parent is not None else 404
        elif relation == "sub_issues":
            payload = [native._link(n) for n in native.children[number]]
        else:
            assert relation == "dependencies" and parts[7] == "blocked_by"
            payload = [native._link(n) for n in native.dependencies[number]]
        return httpx.Response(status, json=copy.deepcopy(payload), request=request, headers={"X-RateLimit-Limit": str(self.budget), "X-RateLimit-Remaining": str(max(0, self.budget - self.wire.total())), "X-RateLimit-Reset": str(int(self.clock + 3600))})

    def reset(self, budget=100000):
        self.adapters.clear()
        self.wire.clear()
        self.other.clear()
        self.budget = budget


class SixNodeNative(issue_execution_support.AdmittedIssueNative):
    meter = None

    def __init__(self, pair, number, *args, **kwargs):
        super().__init__(pair, number, *args, **kwargs)
        FamilyNative.__init__(self, pair, 40, CHILDREN, {42: (41,), 43: (41,), 44: (41, 43), 45: (41, 43)})
        self.issues[40]["sub_issues_summary"] = {"total": 5}
        self.authority_epoch = 0
        self.port = GitHubClient(token="fixture-controller-issue-read")
        self._issue_read_lock = self.port._issue_read_lock
        self._issue_read_generation = self.port._issue_read_generation

    def authority_key_for(self, repository, *, required_permissions=None):
        return f"fixture:{self.authority_epoch}:{repository}:{sorted((required_permissions or {}).items())}"

    def _read(self, kind, method, repository, number, **kwargs):
        self.meter.adapters[kind] += 1
        self.meter.native = self
        return getattr(self.port, method)(repository, number, **kwargs)

    def get_issue_dispatch_snapshot_strict(self, repository, number, **kwargs):
        return self._read("issue", "get_issue_dispatch_snapshot_strict", repository, number, **kwargs)

    def get_parent_issue_details_strict(self, repository, number, **kwargs):
        return self._read("parent", "get_parent_issue_details_strict", repository, number, **kwargs)

    def get_direct_sub_issues_strict(self, repository, number, **kwargs):
        return self._read("children", "get_direct_sub_issues_strict", repository, number, **kwargs)

    def get_blocked_by_strict(self, repository, number, **kwargs):
        return self._read("dependencies", "get_blocked_by_strict", repository, number, **kwargs)

    def api_for(self, repository, **kwargs):
        api = super().api_for(repository, **kwargs)
        for group, names in (("repos", ("get",)), ("git", ("get_ref", "get_commit", "get_tree", "get_blob"))):
            resource = getattr(api, group)
            for name in names:
                original = getattr(resource, name, None)
                if original is not None:

                    def counted(*args, _call=original, _key=(repository, group, name), **options):
                        self.meter.other[_key] += 1
                        return _call(*args, **options)

                    setattr(resource, name, counted)
        return api


@pytest.fixture(autouse=True)
def six_node_family(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    meter = ReadMeter()
    monkeypatch.setattr(SixNodeNative, "meter", meter)
    monkeypatch.setattr(issue_execution_support, "AdmittedIssueNative", SixNodeNative)
    governor = GitHubRequestGovernor(store_path=tmp_path / "read-governor.sqlite3", monotonic=lambda: meter.clock, wall_time=lambda: meter.clock)
    configure_github_request_boundary(governor.admit, governor.observe)
    clients = []

    def cache_client(**_):
        client = httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(meter.request), admission_hook=governor.admit, observation_hook=governor.observe))
        clients.append(client)
        return client

    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", cache_client)
    native = SixNodeNative(PAIR, 41)
    ManagedFamilyAuthority(native).submit("owner/repo", 40, "six-node-submission", pair=PAIR, groups=tuple((n,) for n in CHILDREN), capture_submission=True)
    yield meter
    configure_github_request_boundary(None, None)
    for client in clients:
        client.close()


def run_processing(fixture, meter, monkeypatch, budget=100000, prepare=None):
    def no_cloud(*_args, **_kwargs):
        meter.effects["cloud"] += 1
        raise AssertionError("Ordinary recovered ingress cannot resend implementation work")

    monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient.submit_task", no_cloud)
    monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient.start_task", no_cloud)
    ingress_support.recover_via_cli(fixture)
    native = fixture.native
    native.pr["base"]["sha"] = fixture.case.request.expected_parent
    native.pr["mergeable"] = True
    native.pr["labels"] = []
    native.get_pr_comments = lambda *_: []
    native.get_pr_reviews_strict = lambda *_: []
    native.get_pr_review_threads_strict = lambda *_: []
    install_pr_history(native, fixture.case.request.expected_head)
    admissions = []
    for resource, method, namespace in ((native, "get_pull_request_metadata_strict", "pr-metadata"), (native.pulls, "get", "pr-identity"), (native.pulls, "list", "pr-branch-list")):
        original = getattr(resource, method)

        def counted(*args, _call=original, _namespace=namespace, **kwargs):
            meter.other[("owner/repo", _namespace, "get")] += 1
            return _call(*args, **kwargs)

        monkeypatch.setattr(resource, method, counted)

    def pending_ci(*args, **kwargs):
        admissions.append("ordinary-ci-review-admission")
        return authoritative_ci_status(success=False, in_progress=True, ids=[1])(*args, **kwargs)

    monkeypatch.setattr(pr_processor, "_close_empty_pr", lambda *_: SimpleNamespace(closed=False))
    monkeypatch.setattr(pr_processor, "retry_pending_stale_review_thread_rollbacks", lambda *_a, **_k: [])
    monkeypatch.setattr(pr_processor, "check_github_actions_and_exit_if_in_progress", lambda **_: True)
    monkeypatch.setattr(pr_processor, "_get_mergeable_state", lambda *_: {"mergeable": True, "merge_state_status": "clean"})
    monkeypatch.setattr(pr_processor, "_check_github_actions_status", pending_ci)
    config = AutomationConfig(repo_name="owner/repo")
    config.AUTO_MERGE = False
    config.review_without_merge_pr_url = "https://github.com/owner/repo/pull/91"
    fixture.store = LocalJobStore()  # Reopen after the completed operator receipt.
    if prepare is not None:
        prepare()
    meter.reset(budget)
    collector = get_trace_collector()
    collector.clear()
    with collector.start_execution(repository="owner/repo", item_type="pr", item_number=91, origin="explicit-single-target"), patch.object(pr_processor, "LabelManager") as labels:
        labels.return_value.__enter__.return_value = True
        result = pr_processor.process_pull_request(native, config, "owner/repo", copy.deepcopy(native.pr), force_adversarial_validation=True)
    meter.events = collector.get_snapshot(repository="owner/repo", item_type="pr", item_number=91).events
    print("PR PROCESSING READS", dict(meter.adapters), meter.wire.total(), dict(meter.other), admissions, result.actions_taken)
    assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}
    assert meter.effects == Counter()
    return result, admissions


@pytest.mark.parametrize("reuse,budget,expected_reads,progresses", [(False, 100000, 392, True), (True, 100000, 146, True), (False, 300, 300, False), (True, 300, 146, True)])
def test_ordinary_recovered_review_has_bounded_native_reads(publication_ingress, six_node_family, monkeypatch, reuse, budget, expected_reads, progresses):
    # Disabling only lexical reuse reproduces the old candidate's independent
    # proofs; no ownership or family gate is replaced by a test verdict.
    if not reuse:
        monkeypatch.setattr(family_phase, "recovered_publication_family_phase", lambda *_: nullcontext())
        monkeypatch.setattr("auto_coder.managed_implementation_contract.reuse_verified_implementation_artifacts", lambda: nullcontext())
    result, admissions = run_processing(publication_ingress, six_node_family, monkeypatch, budget)
    assert admissions == (["ordinary-ci-review-admission"] if progresses else []), result.actions_taken
    assert six_node_family.wire.total() == expected_reads
    # Strict adapter calls and physically sent requests are distinct counters:
    # the denied request must not cross the transport boundary.
    assert six_node_family.adapters.total() == expected_reads + (0 if progresses else 1)
    if progresses:
        assert six_node_family.other[("owner/repo", "pr-metadata", "get")] == 8
        assert six_node_family.other[("owner/repo", "pr-branch-list", "get")] == 4
        assert six_node_family.other[("owner/repo", "pr-identity", "get")] == 4
        assert six_node_family.other[("owner/spec", "git", "get_blob")] == (9 if not reuse else 3)
        sweeps = 16 if not reuse else 6
        assert six_node_family.adapters == Counter(children=6 * sweeps, parent=6 * sweeps, dependencies=6 * sweeps, issue=6 * sweeps + (8 if not reuse else 2))
        assert any("checks are still in progress" in action for action in result.actions_taken)
    else:
        assert "rate_limit_cooldown" in str(result.actions_taken)
        assert any(event.kind == EventKind.STAGE_RESULT and event.stage_id == "pr.speculative-jules-authority" and event.outcome == "deferred" for event in six_node_family.events)


@pytest.mark.parametrize(
    "change", ["head", "base_sha", "base_ref", "repository", "head_ref", "owner", "adoption", "job_adoption", "dispatch", "between_phases", "receipt", "family", "stale_family", "closing_member", "truncated", "ambiguous", "authority", "generation", "delivery", "expired", "missing", "supplied_only"]
)
def test_ordinary_recovered_review_rejects_changed_phase_evidence(publication_ingress, six_node_family, monkeypatch, change):
    fixture, meter = publication_ingress, six_node_family
    changed = []

    def mutate(request):
        # The 48 initial reads and 25 independent closing reads form one proof.
        # Mutate at the first closing read or the next proof’s first read.
        if meter.wire.total() != (74 if change == "between_phases" else 73 if change == "closing_member" else 49):
            return None
        changed.append(change)
        native = fixture.native
        if change == "head":
            native.pr["head"]["sha"] = "f" * 40
        elif change == "base_sha":
            native.pr["base"]["sha"] = "f" * 40
        elif change in {"base_ref", "repository", "head_ref"}:
            if change == "repository":
                native.pr["base"]["repo"]["full_name"] = "other/repo"
            else:
                native.pr["base" if change == "base_ref" else "head"]["ref"] = "other"
        elif change == "owner":
            fixture.slots.release(ImplementationOwner("issue", 41))
            assert fixture.slots.reserve_new(ImplementationOwner("issue", 41))
        elif change == "adoption":
            from auto_coder.specification_work_state import WorkStateStore

            with WorkStateStore()._transaction(write=True) as db:
                db.execute("UPDATE work SET adoption=NULL WHERE repo='owner/repo' AND issue=41")
        elif change == "dispatch":
            from auto_coder.issue_dispatch import IssueDispatchGuard

            with IssueDispatchGuard()._connect() as db:
                db.execute("UPDATE issue_dispatch_handoffs SET provider='jules' WHERE issue_number=41")
        elif change == "job_adoption":
            with fixture.store._connect() as db:
                # Job authority is local and is reread after the graph, too.
                db.execute("UPDATE local_jobs SET adopted_specification_id='changed' WHERE job_id=?", (fixture.case.record.job_id,))
        elif change in {"receipt", "between_phases"}:
            with fixture.store._connect() as db:
                db.execute("UPDATE local_job_effects SET state='pending' WHERE job_id=? AND name='operator_recovery'", (fixture.case.record.job_id,))
        elif change in {"family", "truncated"}:
            native.admitted.children[40] = (41, 42, 43, 44)
            if change == "family":
                native.admitted.issues[40]["sub_issues_summary"]["total"] = 4
        elif change == "closing_member":
            native.admitted.issues[41]["updated_at"] = "2026-12-14T00:00:01Z"
        elif change == "stale_family":
            native.admitted.issues[42]["updated_at"] = "2026-12-14T00:00:01Z"
        elif change == "ambiguous":
            return httpx.Response(503, json={"message": "controlled unavailable"}, request=request)
        elif change == "authority":
            native.admitted.authority_epoch += 1
        elif change == "generation":
            native.admitted._issue_read_generation["owner/repo"] = 1
        elif change == "delivery":
            family_phase._phase.get().journal.invalidate(EntityIdentity("owner/repo", "issue", 42), "changed-family", "issues", "edited")
        elif change == "expired":
            phase = family_phase._phase.get()
            phase._expires = phase._clock() - 1
        return None

    def prepare():
        if change == "missing":
            with fixture.store._connect() as db:
                db.execute("DELETE FROM local_job_effects WHERE name='operator_recovery'")
        elif change == "supplied_only":
            with fixture.store._connect() as db:
                db.execute("DELETE FROM local_job_effects WHERE name='operator_recovery'")
            fixture.native.pr["_verified_non_jules_pr_origin"] = "operator-recovery:supplied"
            fixture.native.pr["operator_recovery"] = {"state": "completed"}
        else:
            meter.fault = mutate

    result, admissions = run_processing(fixture, meter, monkeypatch, budget=300, prepare=prepare)
    assert admissions == [], result.actions_taken
    if change in {"generation", "authority", "delivery"}:
        assert "validation invalidated" in str(result.actions_taken)
    assert changed == ([] if change in {"missing", "supplied_only"} else [change])
    assert family_phase._phase.get() is None
    assert meter.wire.total() < 300
    assert any("defer" in action.lower() or "unknown" in action.lower() for action in result.actions_taken)


def test_ordinary_recovered_review_keeps_retired_jules_fence(publication_ingress, six_node_family, monkeypatch):
    result, admissions = run_processing(publication_ingress, six_node_family, monkeypatch, budget=300, prepare=lambda: ingress_support.install_retired_jules_binding(publication_ingress))
    assert admissions == []
    assert "retired" in str(result.actions_taken).lower()
    assert six_node_family.wire.total() == 73
    assert family_phase._phase.get() is None


@pytest.mark.parametrize("repeat_member_reads,latency,reads,progresses", [(True, 1.1, 77, False), (False, 1.1, 146, True), (False, 1.3, 73, False)])
def test_recovered_family_deadline(publication_ingress, six_node_family, monkeypatch, repeat_member_reads, latency, reads, progresses):
    meter = six_node_family
    if repeat_member_reads:
        # Reproduce the pre-fix schedule with the ordinary strict member reads.
        monkeypatch.setattr(family_phase._RecoveredFamilyPhase, "_receipts", family_phase.FamilyRoutingPass._receipts)
    original = family_phase._RecoveredFamilyPhase.__init__

    def timed(self, *args):
        original(self, *args)
        start = self._started
        self._clock = lambda: start + meter.wire.total() * latency

    monkeypatch.setattr(family_phase._RecoveredFamilyPhase, "__init__", timed)
    result, admissions = run_processing(publication_ingress, meter, monkeypatch, budget=300)
    assert admissions == (["ordinary-ci-review-admission"] if progresses else []), result.actions_taken
    assert meter.wire.total() == reads
    if not progresses:
        assert "deadline expired" in str(result.actions_taken)
    assert family_phase._phase.get() is None


@pytest.mark.parametrize("change", ["deadline", "generation", "delivery", "adoption", "job", "owner", "fence_timeout"])
def test_recovered_family_fence_covers_last_pr_read(publication_ingress, six_node_family, monkeypatch, change):
    # Mutate durable state on the last of two independent ingress proofs.
    final_read = 146 if change in {"adoption", "job", "owner"} else 73
    native = publication_ingress.native
    original = native.get_issue_publication_pr_strict
    changed = []

    def read(*args, **kwargs):
        result = original(*args, **kwargs)
        if six_node_family.wire.total() == final_read and not changed:
            changed.append(change)
            if change == "adoption":
                from auto_coder.specification_work_state import WorkStateStore

                with WorkStateStore()._transaction(write=True) as db:
                    db.execute("UPDATE work SET adoption=NULL WHERE repo='owner/repo' AND issue=41")
            elif change == "job":
                with publication_ingress.store._connect() as db:
                    db.execute("UPDATE local_jobs SET adopted_specification_id='changed' WHERE job_id=?", (publication_ingress.case.record.job_id,))
            elif change == "owner":
                publication_ingress.slots.release(ImplementationOwner("issue", 41))
            elif change == "fence_timeout":
                phase = family_phase._phase.get()
                fence = phase._fence

                def slow_fence(plan):
                    revision = fence(plan)
                    phase._expires = phase._clock() - 1
                    return revision

                monkeypatch.setattr(phase, "_fence", slow_fence)
            elif change == "generation":
                native.admitted._issue_read_generation["owner/repo"] = 1
            elif change == "delivery":
                family_phase._phase.get().journal.invalidate(EntityIdentity("owner/repo", "issue", 42), "late-family", "issues", "edited")
            else:
                phase = family_phase._phase.get()
                phase._expires = phase._clock() - 1
        return result

    def prepare():
        monkeypatch.setattr(native, "get_issue_publication_pr_strict", read)

    result, admissions = run_processing(publication_ingress, six_node_family, monkeypatch, budget=300, prepare=prepare)
    assert changed == [change]
    assert admissions == []
    if change in {"deadline", "fence_timeout"}:
        assert "deadline expired" in str(result.actions_taken)
    elif change in {"adoption", "job", "owner"}:
        assert "changed during" in str(result.actions_taken)
    else:
        assert "validation invalidated" in str(result.actions_taken)
    assert six_node_family.wire.total() == final_read
    assert family_phase._phase.get() is None


client = ordinary_cloud.client
published = ordinary_cloud.published
native_target_test_script = ordinary_cloud.native_target_test_script


@pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep", "repair_controller_identity")
def test_ordinary_cloud_ci_does_not_read_source_family(published, six_node_family, monkeypatch):
    meter = six_node_family
    meter.reset()
    meter.fault = lambda request: httpx.Response(403, json={"message": "Issue reads denied"}, request=request)
    result = ordinary_cloud.offer_ci(published, monkeypatch, ordinary=True)
    assert any("Durably admitted" in action for action in result.actions_taken), result.actions_taken
    assert meter.adapters == meter.wire == Counter()
