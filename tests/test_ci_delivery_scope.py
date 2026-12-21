"""Race real durable webhook acceptance against final CI repair admission."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from auto_coder import ci_repair_authority
from auto_coder.ci_observation import ObservationAvailability
from auto_coder.entity_invalidation import DurableInvalidationQueue
from auto_coder.github_ci_observer import ci_read_phase, is_current_ci_observation, observe_ci
from auto_coder.webhook_server import create_app
from tests.test_ci_repair_feedback import NativeCITransport, isolated_ci_feedback_runtime, native_ci_repair, ordinary  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO

pytestmark = [pytest.mark.pr_repair_contract, pytest.mark.usefixtures("isolated_ci_feedback_runtime")]
OTHER = "b" * 40


@pytest.fixture
def deliver(tmp_path):
    path = tmp_path / "inbox.sqlite3"
    engine = SimpleNamespace(invalidations=DurableInvalidationQueue(path))
    with patch("auto_coder.webhook_server.init_dashboard"):
        app = create_app(engine, REPO)

    def post(head, numbers, *, extra=None):
        run = {"id": 300, "workflow_id": 90, "run_attempt": 2, "pull_requests": [{"number": n} for n in numbers]}
        if head:
            run["head_sha"] = head
        if extra:
            run.update(extra)
        response = client.post(
            "/hooks/github",
            json={"repository": {"full_name": REPO}, "action": "in_progress", "workflow_run": run},
            headers={"X-GitHub-Event": "workflow_run", "X-GitHub-Delivery": "delivery"},
        )
        assert response.status_code == 200
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT repository, delivery_id, head_sha, correlation_pending FROM ci_webhook_deliveries").fetchall() == [(REPO, "delivery", head, int(not numbers))]
            assert db.execute("SELECT pr_number FROM ci_delivery_targets ORDER BY pr_number").fetchall() == [(n,) for n in numbers]

    with TestClient(app) as client:
        yield post


@pytest.mark.parametrize(
    "head,numbers,duplicate,expected",
    [
        (OTHER, (PR + 1,), False, (True, False, True)),
        (HEAD, (PR,), False, (False, True, False)),
        (HEAD, (), False, (False, True, False)),
        (HEAD, (), True, (True, True, True)),
        (OTHER, (PR,), False, (False, False, True)),
        (None, (PR + 1,), False, (False, False, False)),
        ("truncated", (PR + 1,), False, (False, False, False)),
    ],
)
def test_delivery_during_concurrent_repair_reads(native_ci_repair, deliver, monkeypatch, head, numbers, duplicate, expected):
    if duplicate:
        deliver(head, numbers)

    ready = Barrier(4, timeout=15)
    release = Event()
    original = NativeCITransport.list_for_ref

    def pause(api, *args, **kwargs):
        result = original(api, *args, **kwargs)
        ready.wait()
        assert release.wait(15)
        return result

    monkeypatch.setattr(NativeCITransport, "list_for_ref", pause)

    class Client:
        def __init__(self, sha):
            self.api = NativeCITransport(head_sha=sha)
            self.get_pull_request_metadata_strict = MagicMock(return_value={"state": "open", "head": {"sha": sha}})

        def api_for(self, *args, **kwargs):
            return self.api

        def authority_key_for(self, *args, **kwargs):
            return "controller"

    def initiate(number, sha):
        client = Client(sha)
        effects = []
        with ci_repair_authority.current_ci_failure_authority(client, REPO, number, sha) as authority:
            if authority.allowed:
                effects.append(authority.head_sha)
        client.get_pull_request_metadata_strict.assert_called_once_with(REPO, number)
        assert client.api.reads == ["workflows", "checks"]
        return effects, authority.snapshot.availability

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(native_ci_repair.submit)
        others = [pool.submit(initiate, PR + 1, OTHER), pool.submit(initiate, PR + 2, HEAD)]
        try:
            ready.wait()
            deliver(head, numbers)
        finally:
            release.set()
        result = first.result()
        assert result.delivered is expected[0]
        assert result.deferred is not expected[0]
        assert native_ci_repair.wham.send_follow_up.call_count == int(expected[0])
        assert native_ci_repair.api.reads == ["workflows", "checks"]
        for future, sha, allowed in zip(others, (OTHER, HEAD), expected[1:], strict=True):
            expected_result = ([sha], ObservationAvailability.KNOWN) if allowed else ([], ObservationAvailability.SUPERSEDED)
            assert future.result() == expected_result


def test_accepted_delivery_after_read_before_effect(native_ci_repair, deliver, monkeypatch):
    guard = ci_repair_authority.ci_observation_merge_authority

    def before_guard(snapshot):
        assert is_current_ci_observation(snapshot)
        deliver(HEAD, (PR,))
        return guard(snapshot)

    monkeypatch.setattr(ci_repair_authority, "ci_observation_merge_authority", before_guard)
    result = native_ci_repair.submit()
    assert result.deferred
    assert "CI evidence was invalidated" in result.actions[-1]
    native_ci_repair.wham.send_follow_up.assert_not_called()


@pytest.mark.parametrize(
    "extra",
    [
        {"sha": HEAD},
        {"pull_requests": [{"number": PR + 1}, {"number": None}]},
        {"pull_requests": [{"number": PR + 1, "head": {"sha": HEAD}}]},
    ],
)
def test_mixed_phase_preserves_other_repository_and_refuses_ambiguous_scope(deliver, extra):
    api = MagicMock()
    api.actions.list_workflow_runs_for_repo.return_value = {"workflow_runs": []}
    api.checks.list_for_ref.return_value = {"check_runs": []}
    with ci_read_phase():
        local = observe_ci(api, "controller", REPO.upper(), PR, HEAD)
        foreign = observe_ci(api, "controller", "owner/other", PR, HEAD)
        deliver(OTHER, (PR + 1,), extra=extra)
        assert not is_current_ci_observation(local)
        assert is_current_ci_observation(foreign)
        assert observe_ci(api, "controller", "owner/other", PR, HEAD) is foreign


def test_matching_delivery_revokes_only_matching_cached_reads(deliver):
    api = MagicMock()
    api.actions.list_workflow_runs_for_repo.return_value = {"workflow_runs": []}
    api.checks.list_for_ref.return_value = {"check_runs": []}
    with ci_read_phase():
        retained = observe_ci(api, "controller", REPO, PR, HEAD)
        revoked = [observe_ci(api, credential, REPO, PR + 1, OTHER) for credential in ("controller", "reviewer")]
        deliver(OTHER, (PR + 1,))
        assert observe_ci(api, "controller", REPO, PR, HEAD) is retained
        assert is_current_ci_observation(retained)
        assert all(not is_current_ci_observation(snapshot) for snapshot in revoked)
        fresh = observe_ci(api, "controller", REPO, PR + 1, OTHER)
        assert is_current_ci_observation(fresh)
        assert fresh.invalidation_epoch == revoked[0].invalidation_epoch + 1
        assert api.actions.list_workflow_runs_for_repo.call_count == api.checks.list_for_ref.call_count == 4


def test_first_send_precedes_waiting_acceptance(native_ci_repair, deliver, monkeypatch):
    from auto_coder import webhook_server

    sending = Event()
    entered = Event()
    order = []
    accept = webhook_server.accept_and_fence_ci_delivery

    def waiting(persist, reason, scope):
        def record():
            order.append("persist")
            return persist()

        entered.set()
        return accept(record, reason, scope)

    monkeypatch.setattr(webhook_server, "accept_and_fence_ci_delivery", waiting)

    def send(*args, **kwargs):
        order.append("send")
        sending.set()
        assert entered.wait(15)
        order.append("sent")
        return native_ci_repair.wham.send_follow_up.return_value

    def post_during_send():
        assert sending.wait(15)
        deliver(HEAD, (PR,))

    native_ci_repair.wham.send_follow_up.side_effect = send
    with ThreadPoolExecutor(max_workers=1) as pool:
        delivery = pool.submit(post_during_send)
        assert native_ci_repair.submit().delivered
        delivery.result()
    assert order == ["send", "sent", "persist"]
    native_ci_repair.wham.send_follow_up.assert_called_once()
