"""Exercise the production registration, private relay and management webhook with local Git objects."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from auto_coder.automation_engine import AutomationEngine
from auto_coder.ci_ready import ReadyUnavailable
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from auto_coder.management.app import create_management_app
from auto_coder.specification_candidate_publication import SpecificationCandidatePublisher
from auto_coder.specification_events import begin_specification, confirm_specification
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository
from tests.ci_ready_support import publish_ready
from tests.management_event_receiver import event_receiver
from tests.test_managed_specification_workflow import FamilyScenario, PlanningRepository, adopt_standalone
from tests.test_management_mcp import _issue, _mcp, real_boundary
from tests.test_management_runtime_mcp import runtime_boundary
from tests.test_specification_candidate_publication import DOCUMENTS, MEMBERS, PAIR, PRODUCT, SPEC, git, make_repo
from tests.test_specification_candidates import Scenario
from tests.test_worker_supervisor_bridge import _live_ready

pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")
TARGET = "beta-worker"


@pytest.fixture
def enabled(tmp_path, monkeypatch):
    path = tmp_path / "events.sqlite"
    monkeypatch.setenv("AUTO_CODER_CI_READY_ENABLED", "1")
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(path))
    monkeypatch.setenv("AUTO_CODER_SPEC_PR_REPOSITORY", SPEC)
    monkeypatch.setenv("AUTO_CODER_REPOSITORY", PRODUCT)
    monkeypatch.delenv("AUTO_CODER_SPEC_PR_EVENTS", raising=False)
    return path


def publication(root, repository=PlanningRepository):
    source = make_repo(root / "p", PRODUCT, "main")
    base = make_repo(root / "s", SPEC, "planned")
    planning = repository(root / "s")
    for member in MEMBERS:
        SpecificationPairStore().bind(member.issue_number, "attempt", PAIR)
    return SpecificationCandidatePublisher(planning), planning, (PAIR, MEMBERS, "attempt", source, DOCUMENTS, base)


def test_existing_mcp_activation_delivers_spec_and_ci_through_signed_bridge(enabled, tmp_path, monkeypatch, runtime_boundary, event_receiver):
    settings, grants, signed, policy, _, release = runtime_boundary
    policy.write_text(policy.read_text().replace("fixture/beta", PRODUCT))
    monkeypatch.setenv("AUTO_CODER_CI_READY_TARGETS", TARGET)
    publisher, planning, args = publication(tmp_path)
    with _live_ready(tmp_path, monkeypatch, "a", {}, target_id=TARGET, repository=PRODUCT) as (_, worker, relay, db, _):

        def reload_app():
            app = create_management_app(settings, grants, worker_clients={TARGET: worker, "release": release})
            return TestClient(app, base_url=settings.oauth.canonical_issuer)

        with reload_app() as client:
            token = _issue(client, settings, signed, "alice", "alice-client")["access_token"]
            params = {"name": "pr.ci_ready", "arguments": {"target_id": TARGET}, "delivery": {"mode": "webhook", "url": event_receiver.url, "secret": event_receiver.secret}}
            for name in ("spec_pr.created", "spec_pr.updated"):
                assert _mcp(client, token, "events/subscribe", 1, dict(params, name=name)).json()["error"]["code"] == -32602
            registration = _mcp(client, token, "events/subscribe", 2, params).json()["result"]
            (sub,) = client.app.state.event_subscriptions.active(TARGET)
            assert sub.subscription_id == registration["id"] and sub.pr_number is None

        # Existing registration and cursor survive reload. No subscription request follows.
        monkeypatch.setenv("AUTO_CODER_SPEC_PR_EVENTS", json.dumps([[sub.subscription_id, sub.activation_id, TARGET, PRODUCT, SPEC]]))
        received = threading.Event()

        def acknowledge(request):
            received.set()
            return b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"

        event_receiver.respond = acknowledge
        binding = publisher.publish(*args)
        first = planning.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
        assert publisher.publish(*args) == binding
        assert relay.watermark().watermark == 2
        with reload_app() as client:
            assert received.wait(12)
            assert client.app.state.event_subscriptions.active(TARGET) == (sub,)
        received.clear()
        changed = {**DOCUMENTS, 17: DOCUMENTS[17].replace("17.", "17 safely.")}
        assert publisher.publish(*args[:4], changed, first) == binding
        second = planning.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
        assert second != first
        publish_ready(db, PRODUCT, 61, second)
        page = relay.read(sub.watermark.split(":")[0], 1)
        created, updated, ci = page.events
        assert not relay.current(page.source_id, created)
        assert relay.current(page.source_id, updated)
        assert relay.current(page.source_id, ci)
        with reload_app() as client:
            assert received.wait(12)
            received.clear()
            assert received.wait(12)
            assert client.app.state.event_subscriptions.active(TARGET) == (sub,)
            assert not client.app.state.management_runtime.journal.list_operations().records
        assert len(event_receiver.verifications) == 1
        assert len(event_receiver.events) == len({e.event_id for e in page.events}) == 3
        for post, event, sha, kind in zip(event_receiver.events, page.events, (first, second, second), ("spec_pr.created", "spec_pr.updated", None), strict=True):
            assert post.signed_by(event_receiver.secret)
            assert post.headers["x-mcp-subscription-id"] == sub.subscription_id
            assert post.headers["webhook-id"] == event.event_id
            data = {"repository": PRODUCT, "pr_number": 61, "head_sha": sha}
            if kind:
                data.update(kind=kind, issues=[17, 19], specification_repository=SPEC)
            assert post.payload == {"name": "pr.ci_ready", "eventId": event.event_id, "timestamp": event.occurred_at, "cursor": None, "data": data}


def test_registered_head_refresh_replay_failure_and_restart(enabled, tmp_path):
    publisher, planning, args = publication(tmp_path)
    engine = AutomationEngine(planning)
    reader = engine.invalidations.readiness.reader(PRODUCT)
    source = reader.watermark().source_id
    binding = publisher.publish(*args)
    (first,) = reader.read(source, 0).events
    assert reader.current(source, first)

    def observe():
        asyncio.run(engine._reconcile_registered_planning_prs(PRODUCT))

    stale = begin_specification(binding, 61)
    old = planning.get_pull_request_metadata_strict(SPEC, 61)
    editor = SimpleNamespace(spec_root=planning.path, spec_ref="refs/heads/" + binding.head_ref)
    head = Scenario.edit_spec(editor, "changes/17.md", "Revised")
    observe()
    confirm_specification(stale, binding, old)
    planning.conversation.append({"id": 22, "body": "private discussion"})
    observe()
    (second,) = reader.read(source, 1).events
    assert (second.kind, second.head_sha, second.issues) == ("spec_pr.updated", head, (17, 19))
    assert not reader.current(source, first) and reader.current(source, second)
    restarted = DurableInvalidationQueue(enabled).readiness.reader(PRODUCT)
    assert not restarted.current(source, second)
    observe()
    assert restarted.current(source, second)
    assert engine.invalidations.invalidate(EntityIdentity(SPEC, "pr", 61), "delivery", "pull_request", "synchronize")
    assert not restarted.current(source, second)
    observe()
    assert restarted.current(source, second)
    assert not engine.invalidations.invalidate(EntityIdentity(SPEC, "pr", 61), "delivery", "pull_request", "synchronize")
    assert restarted.current(source, second)
    planning.pulls[61]["head"]["repo"]["id"] = 400
    observe()
    assert not restarted.current(source, second)
    planning.pulls[61]["head"]["repo"]["id"] = 42
    planning.pulls[61]["state"] = "closed"
    observe()
    assert not restarted.current(source, second)
    planning.pulls[61]["state"] = "open"
    observe()
    assert restarted.current(source, second)
    planning.pulls.pop(61)
    observe()
    assert not restarted.current(source, second)
    assert restarted.watermark().watermark == 2


def test_no_event_for_missing_pair_cleanup_or_retired_role(enabled, tmp_path):
    publisher, planning, args = publication(tmp_path)
    reader = DurableInvalidationQueue(enabled).readiness.reader(PRODUCT)
    source = reader.watermark().source_id
    binding = publisher.publish(*args)
    (first,) = reader.read(source, 0).events
    assert begin_specification(replace(binding, purpose="cancellation_cleanup"), 61) is None
    assert begin_specification(replace(binding, implementation_repository="foreign/product"), 61) is None
    assert begin_specification(replace(binding, repository="foreign/spec"), 61) is None
    native = planning.get_pull_request_metadata_strict(SPEC, 61)
    native["head"]["sha"] = "c" * 40
    for unrelated in (replace(binding, binding_id="unregistered"), replace(binding, members=(17, 21)), replace(binding, pr_number=62)):
        confirm_specification(begin_specification(unrelated, unrelated.pr_number), unrelated, native)
    assert reader.watermark().watermark == 1
    confirm_specification(begin_specification(binding, 61), binding, planning.get_pull_request_metadata_strict(SPEC, 61))
    assert reader.current(source, first)
    WorkflowPrBindingRepository(SPEC).retire(binding.binding_id)
    with pytest.raises(ReadyUnavailable):
        reader.current(source, first)
    confirm_specification(begin_specification(binding, 61), binding, native)
    assert reader.watermark().watermark == 1


def test_initial_submission_and_operator_amendment_use_the_same_registered_path(enabled, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from auto_coder.cli import main
    from auto_coder.specification_work_state import WorkStateStore

    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    reader = env.engine.invalidations.readiness.reader(PRODUCT)
    source = reader.watermark().source_id
    adopt_standalone(env)
    work = WorkStateStore().work(PRODUCT, 7)
    old = work.adopted.commit
    document = tmp_path / "7.md"
    original = git(env.s, "show", old + ":changes/7.md")
    document.write_text(original.replace("value 7", "value 70").replace("equals 7", "equals 70") + "\n")
    args = ["management", "amend-specification", "--repo", PRODUCT, "--issue", "7", "--request-id", "approval", "--expected-commit", old, "--expected-generation", str(work.generation), "--owner-evidence", "decision-12", "--document", str(document)]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, (result.output, result.exception)
    first, amendment = reader.read(source, 0).events
    assert [(event.kind, event.pr_number, event.issues) for event in (first, amendment)] == [("spec_pr.created", 61, (7,)), ("spec_pr.created", 62, (7,))]
    assert reader.current(source, amendment)
    editor = SimpleNamespace(spec_root=env.s, spec_ref="refs/heads/" + env.planning.pulls[62]["head"]["ref"])
    changed = Scenario.edit_spec(editor, "changes/7.md", document.read_text() + "\nAmendment edit\n")
    asyncio.run(env.engine._reconcile_registered_planning_prs(PRODUCT))
    (update,) = reader.read(source, 2).events
    assert (update.kind, update.issues, update.pr_number, update.head_sha) == ("spec_pr.updated", (7,), 62, changed)
    assert reader.current(source, update) and not reader.current(source, amendment)


def test_upgrade_preserves_preexisting_ci_cursor_and_does_not_backfill_old_specifications(enabled, tmp_path, monkeypatch):
    from auto_coder.ci_ready import _SCHEMA

    publisher, planning, args = publication(tmp_path)
    with monkeypatch.context() as disabled:
        disabled.delenv("AUTO_CODER_CI_READY_ENABLED")
        queue = DurableInvalidationQueue(enabled)
        binding = publisher.publish(*args)
        with queue._connection as db:
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO ci_ready_source VALUES(1,?,1)", ("1" * 32,))
            db.execute("INSERT INTO ci_ready_streams VALUES(?,1)", (PRODUCT,))
            db.execute("INSERT INTO ci_ready_events VALUES(?,1,?,?,61,?)", (PRODUCT, "evt_" + "2" * 32, "2026-12-20T06:55:40Z", "a" * 40))

    from uuid import UUID, uuid5

    source = uuid5(UUID(hex="1" * 32), PRODUCT).hex
    engine = AutomationEngine(planning)
    reader = engine.invalidations.readiness.reader(PRODUCT)
    assert reader.watermark().source_id == source
    asyncio.run(engine._reconcile_registered_planning_prs(PRODUCT))
    assert reader.read(source, 1).events == ()
    old = planning.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
    editor = SimpleNamespace(spec_root=planning.path, spec_ref="refs/heads/" + binding.head_ref)
    changed = Scenario.edit_spec(editor, "changes/17.md", "Revised")
    asyncio.run(engine._reconcile_registered_planning_prs(PRODUCT))
    git(planning.path, "update-ref", editor.spec_ref, old, changed)
    asyncio.run(engine._reconcile_registered_planning_prs(PRODUCT))
    one, two = reader.read(source, 1).events
    assert [(event.sequence, event.kind, event.head_sha) for event in (one, two)] == [(2, "spec_pr.updated", changed), (3, "spec_pr.updated", old)]
    assert not reader.current(source, one) and reader.current(source, two)


class HeldCAS(PlanningRepository):
    """Pause the local Git-backed transport on each side of the actual ref change."""

    def __init__(self, checkout):
        super().__init__(checkout)
        self.entered = threading.Event()
        self.allow_write = threading.Event()
        self.accepted = threading.Event()
        self.allow_reply = threading.Event()
        self.failure = None

    def graphql_query(self, mutation, variables, **kwargs):
        self.entered.set()
        assert self.allow_write.wait(20)
        if self.failure == "before":
            raise TimeoutError("Unknown CAS outcome")
        result = super().graphql_query(mutation, variables, **kwargs)
        self.accepted.set()
        assert self.allow_reply.wait(20)
        if self.failure == "after":
            raise TimeoutError("Lost CAS acknowledgement")
        return result


def repair(args, head):
    return (*args[:4], {**DOCUMENTS, 17: DOCUMENTS[17].replace("17.", "17 safely.")}, head)


@pytest.mark.parametrize("lost_reply", [False, True])
def test_held_cas_excludes_overlapping_registered_reads_from_signed_relay(enabled, tmp_path, monkeypatch, lost_reply):
    publisher, planning, args = publication(tmp_path, HeldCAS)
    planning.failure = "after" if lost_reply else None
    with _live_ready(tmp_path, monkeypatch, "a", {}, target_id=TARGET, repository=PRODUCT) as (_, _, relay, db, _):
        engine = AutomationEngine(planning)
        binding = publisher.publish(*args)
        source = relay.watermark().source_id
        (created,) = relay.read(source, 1).events
        assert relay.current(source, created)

        def observe():
            result = asyncio.run(engine._reconcile_registered_planning_prs(PRODUCT, binding_id=binding.binding_id))
            assert result is not None and result.binding_id == binding.binding_id
            return result.head_sha

        change = repair(args, created.head_sha)
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(publisher.publish, *change)
            try:
                assert planning.entered.wait(10)
                assert observe() == created.head_sha
                planning.allow_write.set()
                assert planning.accepted.wait(10)
                changed = git(planning.path, "rev-parse", "refs/heads/" + binding.head_ref)
                assert changed != created.head_sha and not writer.done()
                # The old observation completed before the Git write. No webhook
                # or publication readback has intervened since the ref changed.
                assert not relay.current(source, created)
                assert observe() == changed
                assert relay.read(source, created.sequence).events == ()
                assert not relay.current(source, created)
            finally:
                planning.allow_write.set()
                planning.allow_reply.set()
            if lost_reply:
                with pytest.raises(TimeoutError, match="Lost CAS acknowledgement"):
                    writer.result(timeout=10)
                engine = AutomationEngine(planning)
                assert not relay.current(source, created)
                assert observe() == changed
            else:
                assert writer.result(timeout=10) == binding
        (update,) = relay.read(source, created.sequence).events
        assert (update.kind, update.head_sha, update.issues) == ("spec_pr.updated", changed, (17, 19))
        assert relay.current(source, update) and not relay.current(source, created)
        assert publisher.publish(*change) == binding
        assert planning.cas_writes == 1 and relay.read(source, created.sequence).events == (update,)


def test_failed_first_registered_read_then_cas_emits_update_once(enabled, tmp_path, monkeypatch):
    publisher, planning, args = publication(tmp_path)
    with monkeypatch.context() as disabled:
        disabled.delenv("AUTO_CODER_CI_READY_ENABLED")
        binding = publisher.publish(*args)
    engine = AutomationEngine(planning)
    reader = engine.invalidations.readiness.reader(PRODUCT)
    source = reader.watermark().source_id
    old = planning.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
    native = planning.pulls.pop(61)
    assert asyncio.run(engine._reconcile_registered_planning_prs(PRODUCT, binding_id=binding.binding_id)) is None
    assert reader.watermark().watermark == 0
    planning.pulls[61] = native
    change = repair(args, old)
    assert publisher.publish(*change) == binding
    head = planning.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
    assert head != old and planning.cas_writes == 1
    (update,) = reader.read(source, 0).events
    assert (update.kind, update.head_sha, update.pr_number, update.issues) == ("spec_pr.updated", head, 61, (17, 19))
    assert publisher.publish(*change) == binding
    asyncio.run(engine._reconcile_registered_planning_prs(PRODUCT))
    assert planning.cas_writes == 1 and reader.read(source, 0).events == (update,)
    assert reader.current(source, update)


def test_uncertain_cas_cannot_rearm_its_parent_on_restart(enabled, tmp_path):
    publisher, planning, args = publication(tmp_path, HeldCAS)
    reader = DurableInvalidationQueue(enabled).readiness.reader(PRODUCT)
    source = reader.watermark().source_id
    binding = publisher.publish(*args)
    (created,) = reader.read(source, 0).events
    change = repair(args, created.head_sha)
    planning.allow_write.set()
    planning.allow_reply.set()
    planning.failure = "before"
    with pytest.raises(TimeoutError, match="Unknown CAS outcome"):
        publisher.publish(*change)
    assert planning.cas_writes == 0
    restarted = AutomationEngine(planning)
    reopened = restarted.invalidations.readiness.reader(PRODUCT)
    seen = asyncio.run(restarted._reconcile_registered_planning_prs(PRODUCT, binding_id=binding.binding_id))
    assert seen.head_sha == created.head_sha
    assert not reopened.current(source, created)
    assert reopened.read(source, 0).events == (created,)
    planning.failure = None
    assert publisher.publish(*change) == binding
    (updated,) = reopened.read(source, created.sequence).events
    assert updated.kind == "spec_pr.updated" and updated.head_sha != created.head_sha
    assert reopened.current(source, updated) and not reopened.current(source, created)
    assert planning.cas_writes == 1


def test_unavailable_mutation_fence_prevents_dispatch_and_keeps_ci_readable(enabled, tmp_path):
    import sqlite3
    from contextlib import closing

    publisher, planning, args = publication(tmp_path)
    reader = DurableInvalidationQueue(enabled).readiness.reader(PRODUCT)
    source = reader.watermark().source_id
    binding = publisher.publish(*args)
    (created,) = reader.read(source, 0).events
    ci = publish_ready(enabled, PRODUCT, 61, created.head_sha)
    change = repair(args, created.head_sha)
    with closing(sqlite3.connect(enabled)) as busy:
        busy.execute("BEGIN IMMEDIATE")
        with pytest.raises(ReadyUnavailable):
            publisher.publish(*change)
        assert planning.cas_writes == 0
        assert reader.current(source, ci)
    assert publisher.publish(*change) == binding
    (update,) = reader.read(source, ci.sequence).events
    assert planning.cas_writes == 1
    assert reader.current(source, ci) and reader.current(source, update) and not reader.current(source, created)
