"""Production intake must not re-poll immutable proposals or hold global locks."""

import json
import threading
import traceback
from contextlib import contextmanager
from dataclasses import dataclass

import pytest

from auto_coder import managed_implementation_contract as contracts
from auto_coder import ordinary_repair_proposal as producer
from auto_coder.codex_cloud_client import _codex_followup_state_path
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_ordinary_repair_proposal import prospective, register_covering, stored  # noqa: F401
from tests.test_scoped_review_followup import PR, REPO


@dataclass
class Reads:
    target: int = 0
    review: int = 0
    contract: int = 0
    artifact: int = 0
    render: int = 0
    scope: int = 0


def inside(function):
    return any(frame.name == function for frame in traceback.extract_stack())


@pytest.fixture
def measured(prospective, monkeypatch):
    env = prospective
    reads = Reads()
    depth = threading.local()
    state_lock = ImplementationSlotRepository._state_lock

    @contextmanager
    def observed_lock(self):
        with state_lock(self):
            depth.value = getattr(depth, "value", 0) + 1
            try:
                yield
            finally:
                depth.value -= 1

    monkeypatch.setattr(ImplementationSlotRepository, "_state_lock", observed_lock)
    target = env.github.get_pull_request_metadata_strict.side_effect
    target_value = env.github.get_pull_request_metadata_strict.return_value
    review = env.github.get_pr_review_strict.side_effect
    current = contracts.ManagedImplementationContracts.current
    artifact = contracts.read_native_implementation_artifact
    render = producer.render_ordinary_repair
    get_snapshot = type(env.ledger).get_snapshot
    stage = producer.stage_ordinary_proposal
    results = []

    def network_safe():
        assert getattr(depth, "value", 0) == 0, "Optional live read held the shared slot lock"

    def target_read(*args, **kwargs):
        if inside("stage_ordinary_proposal"):
            reads.target += 1
            network_safe()
        return target(*args, **kwargs) if target else target_value

    def review_read(*args, **kwargs):
        if inside("stage_ordinary_proposal"):
            reads.review += 1
            network_safe()
        return review(*args, **kwargs)

    def current_read(*args, **kwargs):
        if inside("stage_ordinary_proposal"):
            reads.contract += 1
            network_safe()
        return current(*args, **kwargs)

    def artifact_read(*args, **kwargs):
        if inside("stage_ordinary_proposal"):
            reads.artifact += 1
            network_safe()
        return artifact(*args, **kwargs)

    def render_read(*args, **kwargs):
        if inside("stage_ordinary_proposal"):
            reads.render += 1
            network_safe()
        return render(*args, **kwargs)

    def scope_read(*args, **kwargs):
        if inside("stage_ordinary_proposal"):
            reads.scope += 1
        return get_snapshot(*args, **kwargs)

    def stage_read(*args, **kwargs):
        result = stage(*args, **kwargs)
        results.append(result)
        return result

    env.github.get_pull_request_metadata_strict.side_effect = target_read
    env.github.get_pr_review_strict.side_effect = review_read
    monkeypatch.setattr(contracts.ManagedImplementationContracts, "current", current_read)
    monkeypatch.setattr(contracts, "read_native_implementation_artifact", artifact_read)
    monkeypatch.setattr(producer, "render_ordinary_repair", render_read)
    monkeypatch.setattr(type(env.ledger), "get_snapshot", scope_read)
    monkeypatch.setattr(producer, "stage_ordinary_proposal", stage_read)
    return env, reads, results


def test_persisted_and_stale_proposal_polls_are_checked_noops_without_optional_reads(measured, monkeypatch):
    env, reads, results = measured
    native = _codex_followup_state_path(REPO).read_bytes()
    env.run((env.old, env.new))
    assert len(stored(env)) == 1, env.stage_errors
    assert reads.target > 0 and reads.review == 2 and reads.contract > 0
    assert reads.artifact == reads.render == 1 and reads.scope > 0
    assert isinstance(results[-1], producer.PreparedOrdinaryProposal)
    prepared = stored(env)
    counts = vars(reads).copy()

    def no_render(*_args, **_kwargs):
        pytest.fail("A historical prepared record recomposed provider instructions")

    monkeypatch.setattr(producer, "prepare_cloud_task", no_render)
    for stale in (False, True):
        if stale:
            env.new.comments[0].body += "\nSource changed after preparation"
            env.live["base"]["sha"] = "d" * 40
        owner_bytes = env.slots.storage_path.read_bytes()
        for _poll in range(3):
            stages = len(results)
            result = env.run((env.old, env.new))
            assert not result.delivered
            assert len(results) == stages + 1
            assert results[-1] is None  # Never a cached current-authority result.
            assert vars(reads) == counts
            assert env.slots.storage_path.read_bytes() == owner_bytes
            assert stored(env) == prepared
            assert _codex_followup_state_path(REPO).read_bytes() == native
            assert len(env.posts) == 1


@pytest.mark.parametrize("corruption", ["missing-body", "missing-proposal", "bad-revision", "bad-index", "bad-index-type", "legacy-no-index"])
def test_missing_or_corrupt_persisted_proposal_is_held_without_polling_or_renewal(measured, corruption):
    env, reads, _results = measured
    env.run((env.old, env.new))
    assert len(stored(env)) == 1, env.stage_errors
    records = env.slots._read()
    accounting = records[env.owner.key][CodexWorkAccounting._FIELD]
    key = next(iter(accounting[producer.FIELD]))
    if corruption == "missing-body":
        accounting[producer.FIELD].pop(key)
    elif corruption == "missing-proposal":
        accounting[producer.FIELD][key].pop("proposal")
    elif corruption == "bad-revision":
        accounting[producer.FIELD][key]["revision"] = "0" * 64
    elif corruption == "bad-index":
        accounting[producer.INDEX_FIELD][key] = "0" * 64
    elif corruption == "legacy-no-index":
        accounting.pop(producer.INDEX_FIELD)
    else:
        accounting[producer.INDEX_FIELD] = None
    with env.slots._state_lock():
        env.slots._write(records)
    before, native = env.slots.storage_path.read_bytes(), _codex_followup_state_path(REPO).read_bytes()
    counts = vars(reads).copy()
    for _poll in range(2):
        assert not env.run((env.old, env.new)).delivered
        assert vars(reads) == counts
        assert env.slots.storage_path.read_bytes() == before
        assert _codex_followup_state_path(REPO).read_bytes() == native
        assert len(env.posts) == 1


def test_later_coverage_is_not_revalidated_or_renewed_as_cached_authority(measured):
    env, reads, results = measured
    env.run((env.old, env.new))
    prepared, counts = stored(env), vars(reads).copy()
    register_covering(env, "later-covered")
    for _poll in range(2):
        env.run((env.old, env.new))
        assert results[-1] is None
        assert vars(reads) == counts
        assert stored(env) == prepared
        assert len(env.posts) == 1


@pytest.mark.parametrize("change", ["unrelated-owner", "current-owner", "native-receipt"])
def test_live_stage_releases_shared_lock_and_cas_preserves_concurrent_changes(prospective, monkeypatch, change):
    from concurrent.futures import ThreadPoolExecutor

    env = prospective
    at_read, resume = threading.Event(), threading.Event()
    read = env.github.get_pull_request_metadata_strict.side_effect
    value = env.github.get_pull_request_metadata_strict.return_value
    blocked = []

    def pause_read(*args, **kwargs):
        if inside("stage_ordinary_proposal") and not blocked:
            blocked.append(True)
            at_read.set()
            assert resume.wait(10)
        return read(*args, **kwargs) if read else value

    env.github.get_pull_request_metadata_strict.side_effect = pause_read
    native_path = _codex_followup_state_path(REPO)
    native_before = native_path.read_bytes()
    other = ImplementationOwner("issue", 10)
    with ThreadPoolExecutor(max_workers=2) as workers:
        future = workers.submit(env.run, (env.old, env.new))
        try:
            assert at_read.wait(10)

            def mutate():
                # This real shared lock must be available while live I/O waits.
                with env.slots._state_lock():
                    if change == "unrelated-owner":
                        assert ImplementationSlotRepository(REPO, 2).reserve(other)
                    elif change == "current-owner":
                        assert env.slots.record_implementation_pr(env.owner, PR + 100)
                    else:
                        rows = json.loads(native_path.read_text())
                        next(iter(rows.values()))["accepted_at"] = 1.0
                        native_path.write_text(json.dumps(rows))

            mutation = workers.submit(mutate)
            mutation.result(timeout=5)
            native_after = native_path.read_bytes()
            resume.set()
            assert not future.result(timeout=10).delivered
        finally:
            resume.set()
    if change == "unrelated-owner":
        assert len(stored(env)) == 1, env.stage_errors
        assert other.key in env.slots._read()
        assert native_after == native_before
    else:
        assert stored(env) == {}
        assert any("changed" in error for error in env.stage_errors)
    assert native_path.read_bytes() == native_after
    assert len(env.posts) == 1


@pytest.mark.parametrize("bare", [False, True])
def test_ordinary_render_reuses_verified_artifact_once_and_keeps_native_recheck(ordinary, monkeypatch, request, bare):
    _run, old, _new, _wham, github, _incarnation = ordinary
    artifact = contracts.read_native_implementation_artifact
    metadata = github.get_pull_request_metadata_strict.return_value
    calls, targets, helpers = [], [], []
    requirement_texts = producer.ordinary_requirement_texts

    def counted_artifact(*args, **kwargs):
        if inside("ordinary_requirement_texts") or inside("render_ordinary_repair"):
            calls.append(True)
        return artifact(*args, **kwargs)

    def counted_target(*_args, **_kwargs):
        if inside("render_ordinary_repair"):
            targets.append(True)
        return metadata

    def counted_helper(*args, **kwargs):
        helpers.append(True)
        return requirement_texts(*args, **kwargs)

    monkeypatch.setattr(contracts, "read_native_implementation_artifact", counted_artifact)
    monkeypatch.setattr(producer, "ordinary_requirement_texts", counted_helper)
    github.get_pull_request_metadata_strict.side_effect = counted_target
    if bare:
        old.comments[0].body = "Unbounded external ordinary feedback"
        _run((old,))
        assert helpers == []
    else:
        # This fixture traverses the actual canonical ordinary coordinator once.
        request.getfixturevalue("prospective")
    assert calls == [True]
    assert targets == [True]


def test_artifact_reuse_does_not_cache_native_pr_authority_or_custom_readers(prospective):
    from auto_coder.managed_implementation_contract import ManagedContractUnavailable

    env = prospective
    with contracts.reuse_verified_implementation_artifacts():
        actual = contracts.ManagedImplementationContracts(env.github).resolve_pr(REPO, PR)
        env.live["head"]["ref"] = "different-head"
        with pytest.raises(ManagedContractUnavailable, match="does not match its confirmed role"):
            contracts.ManagedImplementationContracts(env.github).resolve_pr(REPO, PR)
    env.live["head"]["ref"] = "work-branch"
    reads = []

    def custom(_adopted):
        reads.append(True)
        return actual.artifact

    with contracts.reuse_verified_implementation_artifacts():
        reader = contracts.ManagedImplementationContracts(env.github, artifact_reader=custom)
        reader.current(REPO, 9)
        reader.current(REPO, 9)
    assert reads == [True, True]
    reads.clear()
    with contracts.reuse_verified_implementation_artifacts():
        reader = contracts.ManagedImplementationContracts(env.github)
        reader.current(REPO, 9)
        reader.artifact_reader = custom
        reader.current(REPO, 9)
        reader.current(REPO, 9)
    assert reads == [True, True]


def test_verified_artifact_reuse_ends_with_the_rendering_scope(prospective, monkeypatch):
    env = prospective
    original = contracts.read_native_implementation_artifact
    calls = []

    def counted(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(contracts, "read_native_implementation_artifact", counted)
    with contracts.reuse_verified_implementation_artifacts():
        contracts.ManagedImplementationContracts(env.github).resolve_pr(REPO, PR)
        contracts.ManagedImplementationContracts(env.github).resolve_pr(REPO, PR)
        assert calls == [True]
    contracts.ManagedImplementationContracts(env.github).resolve_pr(REPO, PR)
    assert calls == [True, True]
    with contracts.reuse_verified_implementation_artifacts():
        contracts.ManagedImplementationContracts(env.github).resolve_pr(REPO, PR)
    assert calls == [True, True, True]
