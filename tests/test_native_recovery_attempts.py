"""Durable native recovery ownership, using real readiness and process contention."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.automation_config import AutomationConfig
from auto_coder.editable_review import bind_editable_review, capture_review_workspace
from auto_coder.git_utils import git_commit_with_retry
from auto_coder.native_test_preparation import prepare_native_recovery
from auto_coder.native_test_recovery import NativeRecoveryIdentity, NativeRecoveryPublication, NativeRecoveryRequest
from auto_coder.validation_runners import ValidationRunnerProfile, validation_runner_configuration_digest, validation_runner_profile_digest

pytestmark = pytest.mark.usefixtures("_use_real_commands")
REPOSITORY = "owner/repo"


def _request() -> NativeRecoveryRequest:
    return NativeRecoveryRequest(REPOSITORY, 10, "head", "base", "snapshot", "manifest", "", "inputs", "profile", "configuration", "tests/selected.py", "selected.py", ("bash", "runner.sh", "selected.py"), 1, "prepare")


def _pending(path: Path, request: NativeRecoveryRequest | None = None):
    request = request or _request()
    store = AdversarialValidationAttemptRepository(REPOSITORY, path)
    attempt = store.start(request.pr_number, request.head_sha)
    identity = NativeRecoveryIdentity(request, "opening-1", attempt.attempt_id, attempt.sequence)
    assert store.stage_native_recovery(identity).phase == "staged"
    publication = NativeRecoveryPublication(75, 301, request.head_sha, attempt.attempt_id, attempt.sequence, "INCONCLUSIVE")
    pending = store.activate_native_recovery(identity, publication, 301, now=100.0)
    assert pending.phase == "pending"
    return store, identity, publication


@pytest.fixture
def native_checkout(tmp_path):
    root = tmp_path / "checkout"
    (root / "tests").mkdir(parents=True)
    (root / "tests/selected.py").write_text("assert True\n")
    (root / ".gitignore").write_text(".agent-tmp/\n")
    (root / "prepare.sh").write_text("set -eu\nmkdir -p .agent-tmp\nprintf 'ready\\n' > .agent-tmp/tool\nprintf 'prepare\\n' >> .agent-tmp/stages\n")
    (root / "readiness.sh").write_text("set -eu\ntest -f .agent-tmp/tool\nprintf 'readiness\\n' >> .agent-tmp/stages\n")
    (root / "runner.sh").write_text("set -eu\nprintf 'test\\n' >> .agent-tmp/stages\n")
    for command in (["git", "init", "-q"], ["git", "config", "user.name", "Recovery Fixture"], ["git", "config", "user.email", "recovery@example.com"], ["git", "add", "."]):
        subprocess.run(command, cwd=root, check=True, capture_output=True)
    assert git_commit_with_retry("Native recovery fixture", cwd=str(root), allow_repair=False).success
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    profile = ValidationRunnerProfile("fixture", ("bash", "runner.sh"), "tests", (".py",), "tests", "none", "none", 10, ("bash",), prepare_argv=("bash", "prepare.sh"), readiness_argv=("bash", "readiness.sh"))
    config = AutomationConfig()
    config.VALIDATION_RUNNER_PROFILES = (profile,)
    request = replace(_request(), head_sha=head, base_sha=head, profile_digest=validation_runner_profile_digest(profile), configuration_digest=validation_runner_configuration_digest((profile,)))
    return root, request, config


def test_activation_is_exact_and_idempotent_across_restart(tmp_path):
    path = tmp_path / "attempts.json"
    store, identity, publication = _pending(path)
    assert store.latest_published_sequence(10, "head") == identity.attempt_sequence
    assert store.get(identity.attempt_id).status == "IN_PROGRESS"
    restarted = AdversarialValidationAttemptRepository(REPOSITORY, path)
    original = restarted.get_native_recovery(10, "head")
    duplicate = restarted.activate_native_recovery(identity, publication, 301, now=9000)
    assert duplicate == original
    assert duplicate.retry_not_before == 160.0
    assert duplicate.identity.request.command == ("bash", "runner.sh", "selected.py")
    assert duplicate.successor_attempt_id == ""
    assert store.reserve_native_recovery(identity, now=159.9) is None


def test_exact_publication_reconciliation_survives_awaiting_acceptance_status(tmp_path):
    path = tmp_path / "attempts.json"
    store = AdversarialValidationAttemptRepository(REPOSITORY, path)
    attempt = store.start(10, "head")
    identity = NativeRecoveryIdentity(_request(), "opening", attempt.attempt_id, attempt.sequence)
    publication = NativeRecoveryPublication(75, 301, "head", attempt.attempt_id, attempt.sequence, "INCONCLUSIVE")
    assert store.stage_native_recovery(identity).phase == "staged"
    # The controller retains publication reconciliation separately when the
    # native result has reached GitHub but confirmation is temporarily unreadable.
    store.finish(attempt.attempt_id, "AWAITING_ACCEPTANCE")
    restarted = AdversarialValidationAttemptRepository(REPOSITORY, path)
    recovered = restarted.activate_native_recovery(identity, publication, 301, now=100)
    assert recovered.phase == "pending"
    assert recovered.retry_not_before == 160
    assert restarted.get(attempt.attempt_id).status == "AWAITING_ACCEPTANCE"
    assert restarted.activate_native_recovery(identity, publication, 301, now=1000) == recovered
    assert restarted.reserve_native_recovery(identity, now=160) is not None


@pytest.mark.parametrize("status", ["ERROR", "BLOCKED", "NEEDS_FIX", "PASS"])
def test_other_terminal_results_cannot_use_pending_publication_reconciliation(tmp_path, status):
    store = AdversarialValidationAttemptRepository(REPOSITORY, tmp_path / "attempts.json")
    attempt = store.start(10, "head")
    identity = NativeRecoveryIdentity(_request(), "opening", attempt.attempt_id, attempt.sequence)
    store.stage_native_recovery(identity)
    store.finish(attempt.attempt_id, status)
    publication = NativeRecoveryPublication(75, 301, "head", attempt.attempt_id, attempt.sequence, "INCONCLUSIVE")
    assert store.activate_native_recovery(identity, publication, 301, now=100) is None
    assert store.get_native_recovery(10).phase == "invalidated"
    assert store.get(attempt.attempt_id).status == status


@pytest.mark.parametrize("field,value", [("review_id", 0), ("reviewer_app_id", 302), ("head_sha", "other"), ("attempt_id", "other"), ("attempt_sequence", 2), ("verdict", "PASS"), ("verdict", "ERROR")])
def test_unconfirmed_or_conflicting_publication_cannot_activate(tmp_path, field, value):
    store = AdversarialValidationAttemptRepository(REPOSITORY, tmp_path / "attempts.json")
    attempt = store.start(10, "head")
    identity = NativeRecoveryIdentity(_request(), "opening", attempt.attempt_id, attempt.sequence)
    store.stage_native_recovery(identity)
    publication = NativeRecoveryPublication(75, 301, "head", attempt.attempt_id, attempt.sequence, "INCONCLUSIVE")
    assert store.activate_native_recovery(identity, replace(publication, **{field: value}), 301) is None
    assert store.get_native_recovery(10).phase == "staged"
    assert store.latest_published_sequence(10, "head") == 0
    assert store.reserve_native_recovery(identity, now=10000) is None


def test_descriptor_is_complete_not_display_metadata(tmp_path):
    request = replace(_request(), requested_target="tests/" + "a" * 6000 + ".py", command=("bash", "runner.sh", "a" * 6000), remaining_corrections=0)
    path = tmp_path / "attempts.json"
    _, identity, _ = _pending(path, request)
    saved = AdversarialValidationAttemptRepository(REPOSITORY, path).get_native_recovery(10)
    assert saved.identity == identity
    assert len(saved.identity.request.command[-1]) == 6000
    assert saved.identity.request.remaining_corrections == 0
    for invalid in ({}, {"diagnostic": "environment unavailable"}, {**request.to_dict(), "remaining_corrections": 2}, {**request.to_dict(), "failure_stage": []}, {**request.to_dict(), "pr_number": True}):
        assert NativeRecoveryRequest.from_dict(invalid) is None
    assert NativeRecoveryRequest.from_dict(json.loads(json.dumps(request.to_dict()))) == request


def test_reserved_record_is_not_reclaimed_after_restart(tmp_path):
    path = tmp_path / "attempts.json"
    store, identity, _ = _pending(path)
    reservation = store.reserve_native_recovery(identity, now=160.0)
    assert reservation is not None
    restarted = AdversarialValidationAttemptRepository(REPOSITORY, path)
    assert restarted.get_native_recovery(10).phase == "reserved"
    assert restarted.reserve_native_recovery(identity, now=100000) is None
    assert restarted.spend_native_recovery(reservation, "stolen_owner") is None
    assert store.spend_native_recovery(reservation, "readiness_failed").phase == "spent"
    assert restarted.get_native_recovery(10).holds_review
    assert restarted.reserve_native_recovery(identity, now=200000) is None
    assert store.latest_sequence(10, "head") == identity.attempt_sequence


@pytest.mark.parametrize("change", ["opening", "base", "manifest", "profile", "input"])
def test_changed_identity_is_permanently_invalidated(tmp_path, change):
    store, identity, _ = _pending(tmp_path / "attempts.json")
    if change == "opening":
        changed = replace(identity, opening_token="opening-2")
    else:
        field = {"base": "base_sha", "manifest": "requirement_manifest_identity", "profile": "configuration_digest", "input": "review_input_context_identity"}[change]
        changed = replace(identity, request=replace(identity.request, **{field: "changed"}))
    assert store.reserve_native_recovery(changed, now=160) is None
    record = store.get_native_recovery(10)
    assert record.phase == "invalidated"
    assert record.identity == identity
    assert store.reserve_native_recovery(identity, now=1000) is None


def test_new_attempt_on_other_head_permanently_invalidates_old_origin(tmp_path):
    store, identity, _ = _pending(tmp_path / "attempts.json")
    newer = store.start(10, "other-head")
    assert store.get_native_recovery(10).phase == "invalidated"
    assert store.reserve_native_recovery(identity, now=10000) is None
    assert store.get(newer.attempt_id).status == "IN_PROGRESS"
    assert store.get(newer.attempt_id).head_sha == "other-head"


def test_real_readiness_allocates_one_successor_without_executing_test(tmp_path, native_checkout):
    root, request, config = native_checkout
    store, identity, _ = _pending(tmp_path / "attempts.json", request)
    reservation = store.reserve_native_recovery(identity, now=160)
    with bind_editable_review(capture_review_workspace(str(root), request.head_sha)):
        prepared = prepare_native_recovery(request, config, str(root))
        assert prepared.readiness is not None
        assert prepared.execution.started is False
        successor = store.consume_native_recovery(reservation, identity, prepared.readiness)
        assert successor is not None
        assert successor.sequence == identity.attempt_sequence + 1
        assert successor.attempt_id != identity.attempt_id
        assert store.consume_native_recovery(reservation, identity, prepared.readiness) is None
        assert store.stage_native_recovery(replace(identity, attempt_id=successor.attempt_id, attempt_sequence=successor.sequence)) is None
    record = AdversarialValidationAttemptRepository(REPOSITORY, store.storage_path).get_native_recovery(10)
    assert record.phase == "consumed"
    assert record.recheck_outcome == "ready"
    assert record.successor_attempt_id == successor.attempt_id
    assert store.get(successor.attempt_id).status == "IN_PROGRESS"
    assert (root / ".agent-tmp/stages").read_text().splitlines() == ["prepare", "readiness"]
    independent = store.start(10, request.head_sha)
    assert store.stage_native_recovery(replace(identity, attempt_id=independent.attempt_id, attempt_sequence=independent.sequence)).phase == "staged"


def test_temporary_unreadability_preserves_pending_without_execution(tmp_path, monkeypatch):
    path = tmp_path / "attempts.json"
    store, identity, _ = _pending(path)
    contents = path.read_bytes()
    with monkeypatch.context() as scoped:
        scoped.setattr(store, "_read", lambda: (_ for _ in ()).throw(OSError("unavailable store")))
        with pytest.raises(OSError, match="unavailable store"):
            store.reserve_native_recovery(identity, now=160)
    assert path.read_bytes() == contents
    assert AdversarialValidationAttemptRepository(REPOSITORY, path).get_native_recovery(10).retry_not_before == 160
    assert store.reserve_native_recovery(identity, now=161) is not None


@pytest.mark.parametrize("after_commit", [False, True])
def test_failed_reservation_write_grants_no_live_owner(tmp_path, monkeypatch, after_commit):
    path = tmp_path / "attempts.json"
    store, identity, _ = _pending(path)
    original = store._write

    def fail(state):
        if after_commit:
            original(state)
        raise OSError("reservation persistence uncertain")

    with monkeypatch.context() as scoped:
        scoped.setattr(store, "_write", fail)
        with pytest.raises(OSError, match="persistence uncertain"):
            store.reserve_native_recovery(identity, now=160)
    restarted = AdversarialValidationAttemptRepository(REPOSITORY, path)
    assert restarted.get_native_recovery(10).phase == ("reserved" if after_commit else "pending")
    if after_commit:
        assert restarted.reserve_native_recovery(identity, now=100000) is None
    assert restarted.latest_sequence(10, "head") == identity.attempt_sequence


@pytest.mark.parametrize("after_commit", [False, True])
def test_failed_successor_write_cannot_replay_uncertain_effect(tmp_path, native_checkout, monkeypatch, after_commit):
    root, request, config = native_checkout
    path = tmp_path / "attempts.json"
    store, identity, _ = _pending(path, request)
    reservation = store.reserve_native_recovery(identity, now=160)
    original = store._write

    def fail(state):
        if after_commit:
            original(state)
        raise OSError("successor persistence uncertain")

    with bind_editable_review(capture_review_workspace(str(root), request.head_sha)):
        readiness = prepare_native_recovery(request, config, str(root)).readiness
        assert readiness is not None
        with monkeypatch.context() as scoped:
            scoped.setattr(store, "_write", fail)
            with pytest.raises(OSError, match="persistence uncertain"):
                store.consume_native_recovery(reservation, identity, readiness)
        assert store.consume_native_recovery(reservation, identity, readiness) is None
        restarted = AdversarialValidationAttemptRepository(REPOSITORY, path)
        assert restarted.consume_native_recovery(reservation, identity, readiness) is None
    state = json.loads(path.read_text())
    record = restarted.get_native_recovery(10)
    assert record.phase == ("consumed" if after_commit else "reserved")
    assert len(state["attempts"]) == (2 if after_commit else 1)
    assert (root / ".agent-tmp/stages").read_text().splitlines() == ["prepare", "readiness"]


def test_newer_start_during_preparation_prevents_consumption(tmp_path, native_checkout):
    root, request, config = native_checkout
    store, identity, _ = _pending(tmp_path / "attempts.json", request)
    reservation = store.reserve_native_recovery(identity, now=160)
    with bind_editable_review(capture_review_workspace(str(root), request.head_sha)):
        readiness = prepare_native_recovery(request, config, str(root)).readiness
        assert readiness is not None
        newer = store.start(10, request.head_sha)
        assert store.consume_native_recovery(reservation, identity, readiness) is None
    assert store.get_native_recovery(10).phase == "invalidated"
    assert store.latest_sequence(10, request.head_sha) == newer.sequence
    assert store.get(newer.attempt_id).status == "IN_PROGRESS"


def test_source_drift_rejects_prepared_handle_without_allocating(tmp_path, native_checkout):
    root, request, config = native_checkout
    store, identity, _ = _pending(tmp_path / "attempts.json", request)
    reservation = store.reserve_native_recovery(identity, now=160)
    with bind_editable_review(capture_review_workspace(str(root), request.head_sha)):
        readiness = prepare_native_recovery(request, config, str(root)).readiness
        assert readiness is not None
        (root / "tests/selected.py").write_text("assert False\n")
        assert store.consume_native_recovery(reservation, identity, readiness) is None
    assert store.get_native_recovery(10).phase == "spent"
    assert store.get_native_recovery(10).recheck_outcome == "rejected"
    assert store.latest_sequence(10, request.head_sha) == identity.attempt_sequence


def _reservation_process(path, identity, root, config, observed, begin, held, release, contention, results, winner):
    class InstrumentedRepository(AdversarialValidationAttemptRepository):
        @contextmanager
        def serialized_transition(self):
            if not winner:
                with self.transition_lock_path.open("a+") as lock:
                    try:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        contention.set()
                    else:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            with super().serialized_transition():
                yield

        def _write(self, state):
            pending_write = any(item.get("native_recovery", {}).get("phase") == "reserved" for item in state["attempts"])
            if winner and pending_write:
                held.set()
                assert release.wait(10)
            super()._write(state)

    store = InstrumentedRepository(REPOSITORY, Path(path))
    assert store.get_native_recovery(10).phase == "pending"
    observed.set()
    assert begin.wait(10)
    reservation = store.reserve_native_recovery(identity, now=160)
    successor = None
    if reservation is not None:
        with bind_editable_review(capture_review_workspace(root, identity.request.head_sha)):
            readiness = prepare_native_recovery(identity.request, config, root).readiness
            assert readiness is not None
            successor = store.consume_native_recovery(reservation, identity, readiness)
    results.put((winner, reservation.reservation_id if reservation else "", successor.attempt_id if successor else ""))


def test_two_processes_contend_for_one_reservation_and_one_successor(tmp_path, native_checkout):
    root, request, config = native_checkout
    path = tmp_path / "attempts.json"
    store, identity, _ = _pending(path, request)
    context = multiprocessing.get_context("fork")
    observed = [context.Event(), context.Event()]
    begin = [context.Event(), context.Event()]
    held, release, contention = context.Event(), context.Event(), context.Event()
    results = context.Queue()
    processes = [context.Process(target=_reservation_process, args=(str(path), identity, str(root), config, observed[index], begin[index], held, release, contention, results, index == 0)) for index in range(2)]
    for process in processes:
        process.start()
    try:
        assert all(event.wait(10) for event in observed)
        begin[0].set()
        assert held.wait(10)
        begin[1].set()
        assert contention.wait(10), "The losing process must actually contend on the OS lock"
        release.set()
        outcomes = [results.get(timeout=15) for _ in processes]
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
    finally:
        release.set()
        for event in begin:
            event.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)
    assert len([outcome for outcome in outcomes if outcome[1]]) == 1
    assert len([outcome for outcome in outcomes if outcome[2]]) == 1
    restarted = AdversarialValidationAttemptRepository(REPOSITORY, path)
    record = restarted.get_native_recovery(10)
    assert record.phase == "consumed"
    assert record.successor_sequence == identity.attempt_sequence + 1
    assert restarted.reserve_native_recovery(identity, now=100000) is None
    assert len(json.loads(path.read_text())["attempts"]) == 2
    assert (root / ".agent-tmp/stages").read_text().splitlines() == ["prepare", "readiness"]


def test_callers_inside_publication_fence_do_not_take_it_twice(tmp_path):
    store = AdversarialValidationAttemptRepository(REPOSITORY, tmp_path / "attempts.json")
    attempt = store.start(10, "head")
    identity = NativeRecoveryIdentity(_request(), "opening", attempt.attempt_id, attempt.sequence)
    publication = NativeRecoveryPublication(75, 301, "head", attempt.attempt_id, attempt.sequence, "INCONCLUSIVE")
    with store.serialized_transition():
        assert store.stage_native_recovery(identity, transition_locked=True).phase == "staged"
        assert store.activate_native_recovery(identity, publication, 301, now=100, transition_locked=True).phase == "pending"
        reservation = store.reserve_native_recovery(identity, now=160, transition_locked=True)
        assert reservation is not None
        assert store.spend_native_recovery(reservation, "failed", transition_locked=True).phase == "spent"
        store.invalidate_native_recovery(identity.attempt_id, "changed", transition_locked=True)
    assert store.get_native_recovery(10).phase == "invalidated"
