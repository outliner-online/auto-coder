"""Signed intake, real worker processing and mounted PR diagnostics for #3326/#3329."""

import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from auto_coder import pr_processor
from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine, _MergeOperationResumeHandler, _PrProcessingStageHandler
from auto_coder.ci_ready import CIReadyReader
from auto_coder.entity_invalidation import DurableInvalidationQueue, EntityIdentity
from auto_coder.execution_trace import get_trace_collector
from auto_coder.util.github_request_outcome import boundary_hooks, configure_github_request_boundary
from auto_coder.webhook_server import create_app
from tests.ci_ready_support import publish_ready
from tests.test_ci_ready_evaluation import BRANCH_READS, CHECK, HEAD, INVENTORY, REPO, STATUS, NativeCI
from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail
from tests.test_pr_ci_diagnostic_reads import ordinary_ci as ordinary_ci


@pytest.fixture
def worker(ordinary_ci, monkeypatch):
    state, client, _, _, effects = ordinary_ci
    monkeypatch.setenv("AUTO_CODER_CI_READY_ENABLED", "1")
    wire = NativeCI()
    wire.pr.update(state.pr, merged=False, draft=False, id=17, mergeable_state="clean")
    wire.pr["user"]["id"] = 401
    hooks = boundary_hooks()
    engine = AutomationEngine(client, AutomationConfig(cloud_mode=False))
    configure_github_request_boundary(*hooks)
    get_trace_collector().clear()
    unexpected = []

    def send(_transport, request):
        try:
            assert request.method == "GET"
            assert request.url.host == "api.github.com"
            return wire.respond(request)
        except Exception as exc:
            unexpected.append(str(exc))
            raise

    def ordinary_review(*args, **kwargs):
        effects.append("ordinary review")
        return pr_processor.PRActionList()

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(pr_processor, "_coordinate_pr_review", ordinary_review)
    yield engine, wire, effects
    assert not unexpected
    get_trace_collector().clear()


def _deliver(engine, *, kind="check_run", operation=CHECK, delivery="native-1", repository=REPO):
    if kind == "status":
        payload = {**operation, "sha": HEAD}
    else:
        payload = {"action": "completed", kind: {**operation, "pull_requests": [{"number": 7}]}}
    payload["repository"] = {"full_name": repository}
    body = json.dumps(payload).encode()
    secret = "test-webhook"
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    with patch("auto_coder.webhook_server.init_dashboard"):
        app = create_app(engine, REPO, github_secret=secret)
    with TestClient(app) as client:
        return client.post("/hooks/github", content=body, headers={"Content-Type": "application/json", "X-GitHub-Event": kind, "X-GitHub-Delivery": delivery, "X-Hub-Signature-256": signature})


def _process(engine):
    queue = engine.invalidations
    with patch("auto_coder.entity_invalidation.time.time", return_value=time.time() + 3):
        assert queue.promote_due_ci(REPO) == 1
    claim = queue.claim(REPO)
    assert claim and queue.begin_processing(claim)
    candidate = engine._create_candidate_from_single(REPO, "pr", 7, propagate_errors=True)
    assert candidate and candidate.ready_target
    candidate.invalidation_generation = claim.generation
    result = engine._process_single_candidate(REPO, candidate, origin="durable-invalidation-worker")
    assert not result.error, result
    queue.complete(claim)
    return result


def _observations():
    return [event for event in get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=7).events if event.stage_id == "pr.ci-readiness"]


def test_signed_check_worker_and_mounted_decision(worker):
    engine, wire, effects = worker
    reader = CIReadyReader(REPO)
    source = reader.watermark().source_id
    assert _deliver(engine, repository="other/repo").status_code == 403
    assert _deliver(engine).status_code == 200
    assert _deliver(engine).status_code == 200
    assert wire.sent == []
    result = _process(engine)
    assert effects == ["ordinary review"], (result, wire.sent)
    assert [entry for entry in wire.sent if entry[0] != "pulls/7"] == INVENTORY * 2 + BRANCH_READS
    (event,) = reader.read(source, 0).events
    assert reader.current(source, event)
    (observation,) = _observations()
    assert observation.outcome == "completed"
    assert observation.facts["status"] == "retained" and observation.facts["examined_head"] == HEAD
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", 7)
        _assert_required_stage_visible(diagram, "required CI readiness")
    assert "test-webhook" not in diagram and "native-1" not in diagram
    assert engine.invalidations._connection.execute("SELECT COUNT(*) FROM ci_webhook_deliveries").fetchone() == (1,)


def test_signed_status_after_native_sha_correlation(worker):
    engine, wire, effects = worker
    wire.branch["protection"]["required_status_checks"]["contexts"].append("external")
    wire.statuses = [STATUS]
    assert _deliver(engine, kind="status", operation=STATUS).status_code == 200
    assert wire.sent == []
    with patch("auto_coder.entity_invalidation.time.time", return_value=time.time() + 3):
        assert engine.invalidations.claim_ci_correlation(REPO) == HEAD
        assert engine.invalidations.finish_ci_correlation(REPO, HEAD, [7])
    _process(engine)
    reader = engine.invalidations.readiness.reader(REPO)
    source = reader.watermark().source_id
    (event,) = reader.read(source, 0).events
    assert reader.current(source, event)
    assert effects == ["ordinary review"]
    assert [entry for entry in wire.sent if entry[0] != "pulls/7"] == INVENTORY * 2 + BRANCH_READS
    assert _observations()[0].facts["status"] == "retained"


@pytest.mark.parametrize("problem", ["pending", "unrelated", "unprotected", "unavailable", "wrong-app", "missing-requirement", "storage-error"])
def test_suppress_without_changing_ordinary_route_or_submitting_more_work(worker, problem):
    engine, wire, effects = worker
    operation = CHECK
    if problem == "pending":
        wire.runs[0].update(status="in_progress", conclusion=None)
    elif problem == "unrelated":
        operation = {**CHECK, "name": "unrelated", "id": 701}
        wire.checks.append(operation)
    elif problem == "unprotected":
        wire.branch["protected"] = False
    elif problem == "unavailable":
        wire.deny = ("branches/main", 1)
    elif problem == "wrong-app":
        operation = {**CHECK, "app": {"id": 4}}
    elif problem == "missing-requirement":
        wire.branch["protection"]["required_status_checks"]["contexts"].append("absent")
    elif problem == "storage-error":
        with engine.invalidations._connection as db:
            db.execute("""CREATE TRIGGER reject_event BEFORE INSERT ON ci_ready_events
                          BEGIN SELECT RAISE(ABORT,'event store unavailable'); END""")
    assert _deliver(engine, operation=operation).status_code == 200
    _process(engine)
    assert effects == ([] if problem == "pending" else ["ordinary review"])
    assert CIReadyReader(REPO).watermark().watermark == 0
    (observation,) = _observations()
    assert observation.outcome == ("unknown" if problem == "storage-error" else "skipped")
    extra = [] if problem in {"pending", "wrong-app"} else BRANCH_READS[:1] if problem in {"unprotected", "unavailable"} else BRANCH_READS
    assert [entry for entry in wire.sent if entry[0] != "pulls/7"] == INVENTORY * 2 + extra


@pytest.mark.parametrize("change", ["synchronize", "retarget", "before-commit"])
def test_final_metadata_read_fenced_across_independent_acceptance(worker, change, monkeypatch):
    engine, wire, effects = worker
    store = engine.invalidations.readiness
    second = DurableInvalidationQueue(store.path)
    assert _deliver(engine).status_code == 200
    at_final, resume = Event(), Event()
    original = wire.respond
    publish = store.publish

    def blocked_response(request):
        response = original(request)
        if change != "before-commit" and request.url.path.endswith("/pulls/7") and BRANCH_READS[-1] in wire.sent:
            # The server already built the stale response. Accept the native
            # invalidation on a separate connection while the read is in flight.
            at_final.set()
            assert resume.wait(10)
        return response

    def blocked_commit(verdict):
        assert verdict.completion.delivery_id == "native-1"
        if change == "before-commit":
            at_final.set()
            assert resume.wait(10)
        return publish(verdict)

    monkeypatch.setattr(wire, "respond", blocked_response)
    monkeypatch.setattr(store, "publish", blocked_commit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(_process, engine)
        try:
            assert at_final.wait(10), wire.sent
            if change == "retarget":
                wire.pr["base"]["ref"] = "release"
            else:
                wire.pr["head"]["sha"] = "b" * 40
            assert second.invalidate(EntityIdentity(REPO, "pr", 7), "later", "pull_request", "edited" if change == "retarget" else "synchronize")
        finally:
            resume.set()
        result.result()
    assert effects == ["ordinary review"]
    assert store.reader(REPO).watermark().watermark == 0
    assert second.pending_count(REPO) == 1
    assert _observations()[0].facts["status"] == ("superseded" if change == "before-commit" else "unconfirmed")


@pytest.mark.parametrize("origin", ["pending", "merge-resumption", "confirmed-merge", "absent"])
def test_revoke_without_waiting_for_lifecycle_webhook(worker, origin, monkeypatch):
    engine, wire, effects = worker
    store = engine.invalidations.readiness
    event = publish_ready(store.path, REPO, 7, HEAD)
    reader = store.reader(REPO)
    source = reader.watermark().source_id
    assert reader.current(source, event)
    if origin == "pending":
        wire.pr["head"]["sha"] = "c" * 40
        outcome, _ = _PrProcessingStageHandler(engine, REPO)._run_impl(SimpleNamespace(identity=SimpleNamespace(revision=HEAD)), 7)
        assert outcome.superseded
    elif origin == "merge-resumption":
        wire.pr.update(state="closed", merged=True)
        monkeypatch.setattr(engine, "_reconcile_terminal_pr_resumption", lambda *_: False)
        operation = SimpleNamespace(identity=SimpleNamespace(repository=REPO), status=None)
        assert _MergeOperationResumeHandler(engine, REPO)._run_impl(operation, 7).value == "deferred"
    elif origin == "confirmed-merge":
        # The durable merge receipt is authoritative even when unrelated
        # product settlement has not finished and the callback must defer.
        deferred = SimpleNamespace(permitted_to_finalize=False, reason="product settlement pending")
        monkeypatch.setattr("auto_coder.specification_product_merge.product_merge_policy", lambda _: SimpleNamespace(reconcile=lambda *_: deferred))
        assert not pr_processor._finalize_merge_success(REPO, 7, "squash", engine.github)
        assert wire.sent == []
    else:
        monkeypatch.setattr(wire, "respond", lambda _: httpx.Response(404, json={"message": "Not Found"}))
        monkeypatch.setattr(engine, "_schedule_pr_owner_reclamation", lambda *_: None)
        assert engine._create_candidate_from_single(REPO, "pr", 7, propagate_errors=True) is None
    assert not reader.current(source, event)
    assert effects == []
    assert all(endpoint == "pulls/7" for endpoint, _ in wire.sent)
