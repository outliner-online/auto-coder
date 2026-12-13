"""Exercise the exact deployed guard and current guard against one real store."""

import sqlite3
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from auto_coder import issue_dispatch as current
from auto_coder.cloud_manager import CloudManager
from auto_coder.cloud_run import CloudRunRepository
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from auto_coder.issue_provider_deferral import IssueProviderReadDeferral
from tests.test_ordinary_cloud_read_deferral import DispatchScenario

BASE = "9b9dce266e35f139ceb37c67b1a8cf2fe687db96"
pytestmark = [pytest.mark.usefixtures("_use_real_commands"), pytest.mark.real_specification_repository_admission]


def load_deployed(monkeypatch, name):
    # Load the real immutable old source; no implementation is mirrored here.
    source = subprocess.run(["git", "show", f"{BASE}:src/auto_coder/{name}.py"], check=True, capture_output=True, text=True).stdout
    module = ModuleType(f"auto_coder._{name}_deployed_9b9dce26")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(compile(source, f"{BASE}/src/auto_coder/{name}.py", "exec"), module.__dict__)
    return module


@pytest.fixture
def deployed(monkeypatch):
    return load_deployed(monkeypatch, "issue_dispatch")


def guard(module, tmp_path):
    return module.IssueDispatchGuard(
        tmp_path / "shared.sqlite3",
        cloud_run_repository_factory=lambda repo: CloudRunRepository(repo, tmp_path / "runs.json"),
        cloud_manager_factory=lambda repo: CloudManager(repo, tmp_path / "cloud.csv"),
    )


def identity(module, number=17):
    return module.IssueAttemptIdentity("owner", "repo", number, "0")


def raw_row(tmp_path, number=17):
    with sqlite3.connect(tmp_path / "shared.sqlite3") as db:
        return db.execute("SELECT * FROM issue_dispatch_handoffs WHERE issue_number=?", (number,)).fetchone()


def side_count(tmp_path):
    with sqlite3.connect(tmp_path / "shared.sqlite3") as db:
        return db.execute("SELECT COUNT(*) FROM issue_dispatch_read_deferrals").fetchone()[0]


def retain_wait(tmp_path, phase):
    g = guard(current, tmp_path)
    claim = g.reserve(identity(current), current.CandidateHandoff("codex-cloud", "codex-cloud"))
    assert claim.admitted and g.mark_invocation_started(claim)
    evidence = IssueProviderReadDeferral("owner/repo", 17, "adopted-revision", "0", claim.claim_incarnation, phase, "rate_limit_cooldown", 2000000490.0)
    result = g.finalize(claim, current.AdapterOutcome(current.DispatchOutcome.DEFERRED, diagnostic="exact unsent read wait", read_deferral=evidence))
    assert result.read_deferral == evidence
    return claim, evidence


def test_exact_old_new_old_fresh_and_historical_ownership_survive(tmp_path, deployed):
    old = guard(deployed, tmp_path)
    candidate = deployed.CandidateHandoff("codex-cloud", "codex-cloud")
    assert old.reserve(identity(deployed, 17), candidate).admitted
    for number, state, reference in [(21, deployed.DispatchOutcome.INDETERMINATE, ""), (20, deployed.DispatchOutcome.REMOTE_ACCEPTED, "accepted-20")]:
        claim = old.reserve(identity(deployed, number), candidate)
        assert claim.admitted and old.mark_invocation_started(claim)
        assert old.finalize(claim, deployed.AdapterOutcome(state, reference)).outcome is state
    originals = {number: raw_row(tmp_path, number) for number in (17, 20, 21)}
    assert guard(current, tmp_path).reserve(identity(current, 18), current.CandidateHandoff("codex-cloud", "codex-cloud")).admitted
    assert guard(deployed, tmp_path).reserve(identity(deployed, 19), candidate).admitted
    calls = []
    for module in (deployed, current, deployed):
        for number, expected in [(17, "indeterminate"), (21, "indeterminate"), (20, "remote_accepted")]:
            result = guard(module, tmp_path).dispatch_candidates(identity(module, number), [module.CandidateHandoff("codex-cloud", "codex-cloud")], lambda _: calls.append("provider") or module.AdapterOutcome(module.DispatchOutcome.INDETERMINATE))
            assert result.outcome.value == expected
            assert not result.admitted
    assert calls == []
    assert {number: raw_row(tmp_path, number) for number in (17, 20, 21)} == originals
    with sqlite3.connect(tmp_path / "shared.sqlite3") as db:
        columns = db.execute("PRAGMA table_info(issue_dispatch_handoffs)").fetchall()
    assert len(columns) == 13
    assert "read_deferral" not in {column[1] for column in columns}
    assert side_count(tmp_path) == 0


@pytest.mark.parametrize("phase", ["provider-entry", "fenced-revalidation"])
def test_new_old_new_unfinished_wait_never_releases_early_or_duplicates(tmp_path, monkeypatch, deployed, phase):
    clock = [2000000000.0]
    monkeypatch.setattr(current, "time", SimpleNamespace(time=lambda: clock[0]))
    claim, evidence = retain_wait(tmp_path, phase)
    before = raw_row(tmp_path)
    calls = []
    for now in (evidence.retry_at - 1, evidence.retry_at, evidence.retry_at + 1):
        clock[0] = now
        old = guard(deployed, tmp_path)
        observed = old.dispatch_candidates(identity(deployed), [deployed.CandidateHandoff("codex-cloud", "codex-cloud")], lambda _: calls.append("old-provider") or deployed.AdapterOutcome(deployed.DispatchOutcome.INDETERMINATE))
        assert observed.outcome is deployed.DispatchOutcome.DEFERRED and not observed.admitted
        assert raw_row(tmp_path) == before
        restored = guard(current, tmp_path).inspect(identity(current))
        assert restored.read_deferral == evidence
    clock[0] = evidence.retry_at - 0.01
    early = guard(current, tmp_path).dispatch_candidates(identity(current), [current.CandidateHandoff("codex-cloud", "codex-cloud")], lambda _: calls.append("early-provider") or current.AdapterOutcome(current.DispatchOutcome.INDETERMINATE))
    assert early.read_deferral == evidence
    assert calls == [] and side_count(tmp_path) == 1
    clock[0] = evidence.retry_at

    def accepted(_):
        calls.append("current-provider")
        return current.AdapterOutcome(current.DispatchOutcome.REMOTE_ACCEPTED, "accepted-after-wait")

    sent = guard(current, tmp_path).dispatch_candidates(identity(current), [current.CandidateHandoff("codex-cloud", "codex-cloud")], accepted)
    assert sent.outcome is current.DispatchOutcome.REMOTE_ACCEPTED
    assert sent.claim_incarnation != claim.claim_incarnation
    assert side_count(tmp_path) == 0
    for module in (deployed, current):
        result = guard(module, tmp_path).dispatch_candidates(identity(module), [module.CandidateHandoff("codex-cloud", "codex-cloud")], lambda _: calls.append("duplicate-provider") or module.AdapterOutcome(module.DispatchOutcome.INDETERMINATE))
        assert result.outcome.value == "remote_accepted"
        assert result.provider_reference == "accepted-after-wait"
    assert calls == ["current-provider"]


@pytest.mark.parametrize("change", ["indeterminate", "accepted", "same-state-update", "incarnation", "missing-side"])
def test_old_writer_change_cannot_reuse_stale_side_evidence(tmp_path, monkeypatch, deployed, change):
    monkeypatch.setattr(current, "time", SimpleNamespace(time=lambda: 2000000000.0))
    claim, evidence = retain_wait(tmp_path, "fenced-revalidation")
    old = guard(deployed, tmp_path)
    old_claim = old.inspect(identity(deployed))
    if change == "missing-side":
        with guard(current, tmp_path)._connect() as db:
            db.execute("DELETE FROM issue_dispatch_read_deferrals")
    elif change == "incarnation":
        with old._connect() as db:
            db.execute("UPDATE issue_dispatch_handoffs SET incarnation='another-owner' WHERE issue_number=17")
    else:
        outcome, reference = {
            "indeterminate": (deployed.DispatchOutcome.INDETERMINATE, ""),
            "accepted": (deployed.DispatchOutcome.REMOTE_ACCEPTED, "historical-accepted"),
            "same-state-update": (deployed.DispatchOutcome.DEFERRED, ""),
        }[change]
        old.finalize(old_claim, deployed.AdapterOutcome(outcome, reference, "old writer changed this row"))
    before = raw_row(tmp_path)
    monkeypatch.setattr(current, "time", SimpleNamespace(time=lambda: evidence.retry_at + 100))
    calls = []
    current_guard = guard(current, tmp_path)
    result = current_guard.dispatch_candidates(identity(current), [current.CandidateHandoff("codex-cloud", "codex-cloud")], lambda _: calls.append("provider") or current.AdapterOutcome(current.DispatchOutcome.INDETERMINATE))
    assert result.read_deferral is None and not result.admitted
    assert result.outcome is {"indeterminate": current.DispatchOutcome.INDETERMINATE, "accepted": current.DispatchOutcome.REMOTE_ACCEPTED, "same-state-update": current.DispatchOutcome.DEFERRED, "incarnation": current.DispatchOutcome.DEFERRED, "missing-side": current.DispatchOutcome.DEFERRED}[change]
    assert raw_row(tmp_path) == before and calls == []


@pytest.mark.parametrize("failure", ["insert", "delete"])
def test_side_evidence_write_and_cleanup_are_atomic_with_guard(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(current, "time", SimpleNamespace(time=lambda: 2000000000.0))
    g = guard(current, tmp_path)
    if failure == "insert":
        claim = g.reserve(identity(current), current.CandidateHandoff("codex-cloud", "codex-cloud"))
        assert g.mark_invocation_started(claim)
        before = raw_row(tmp_path)
        evidence = IssueProviderReadDeferral("owner/repo", 17, "adoption", "0", claim.claim_incarnation, "provider-entry", "rate_limit_cooldown", 2000000490.0)
    else:
        claim, evidence = retain_wait(tmp_path, "provider-entry")
        before = raw_row(tmp_path)
    with g._connect() as db:
        db.execute(f"CREATE TRIGGER refuse_side_write BEFORE {failure.upper()} ON issue_dispatch_read_deferrals BEGIN SELECT RAISE(ABORT, 'isolated side write failure'); END")
    if failure == "insert":
        result = g.finalize(claim, current.AdapterOutcome(current.DispatchOutcome.DEFERRED, read_deferral=evidence))
        assert not result.tracking_complete and result.read_deferral is None
        assert g.inspect(identity(current)).outcome is current.DispatchOutcome.INDETERMINATE
        assert side_count(tmp_path) == 0
    else:
        monkeypatch.setattr(current, "time", SimpleNamespace(time=lambda: evidence.retry_at))
        result = g.reserve(identity(current), current.CandidateHandoff("codex-cloud", "codex-cloud"))
        assert not result.admitted and not result.tracking_complete
        assert g.inspect(identity(current)).read_deferral == evidence
        assert side_count(tmp_path) == 1
    assert raw_row(tmp_path) == before


@pytest.mark.parametrize("site", ["provider-entry", "fenced-revalidation"])
def test_real_ordinary_adopted_wait_survives_old_guard_and_resumes_once(tmp_path, monkeypatch, deployed, site):
    s = DispatchScenario(tmp_path, monkeypatch)
    s.site = site
    first = s.dispatch().result
    assert first.outcome is current.DispatchOutcome.DEFERRED
    assert first.read_deferral.phase == site
    old = deployed.IssueDispatchGuard()
    old_identity = deployed.IssueAttemptIdentity(*first.identity.full_repository_name.split("/"), 17, "0")
    calls = []
    suppressed = old.dispatch_candidates(old_identity, [deployed.CandidateHandoff("codex-cloud", "codex-cloud")], lambda _: calls.append("old-provider") or deployed.AdapterOutcome(deployed.DispatchOutcome.INDETERMINATE))
    assert suppressed.outcome is deployed.DispatchOutcome.DEFERRED
    s.site, s.clock = "", s.deadline - 1
    assert s.dispatch().result.read_deferral == first.read_deferral
    assert s.provider.calls == calls == []
    s.clock = s.deadline
    sent = s.dispatch().result
    assert sent.outcome is current.DispatchOutcome.REMOTE_ACCEPTED
    assert sent.identity == first.identity
    assert s.provider.calls == [(first.identity.full_repository_name, "main")]
    assert old.inspect(old_identity).outcome is deployed.DispatchOutcome.REMOTE_ACCEPTED
    assert s.dispatch().result.provider_reference == sent.provider_reference
    assert s.provider.calls == [(first.identity.full_repository_name, "main")]


def test_native_queue_footprint_remains_readable_and_writable_by_old_version(tmp_path, monkeypatch):
    deployed_queue = load_deployed(monkeypatch, "entity_invalidation")
    clock = SimpleNamespace(time=lambda: 2000000000.0)
    monkeypatch.setattr(deployed_queue, "time", clock)
    monkeypatch.setattr("auto_coder.entity_invalidation.time", clock)
    old = deployed_queue.DurableInvalidationQueue(tmp_path / "native.sqlite3")
    old.invalidate(deployed_queue.EntityIdentity("owner/repo", "issue", 17))
    before = old._connection.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    _, evidence = retain_wait(tmp_path, "provider-entry")
    latest = DurableInvalidationQueue(tmp_path / "native.sqlite3")
    latest.retain_issue_dispatch_wait(evidence, evidence.retry_at)
    assert latest._connection.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall() == before
    reopened = deployed_queue.DurableInvalidationQueue(tmp_path / "native.sqlite3")
    old_identity = deployed_queue.EntityIdentity("owner/repo", "issue", 17)
    assert reopened.get_deferred(old_identity).retry_not_before == evidence.retry_at
    assert reopened.get_deferred(old_identity).reason == "issue_provider_read_deferred"
    assert reopened.invalidate(deployed_queue.EntityIdentity("owner/repo", "issue", 18))
    assert reopened.claim("owner/repo").identity.number == 18
    assert latest.get_deferred(EntityIdentity("owner/repo", "issue", 17)).retry_not_before == evidence.retry_at
