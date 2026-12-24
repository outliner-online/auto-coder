"""Managed publication recovery keeps the admitted repository's App authority."""

import asyncio
import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace

import httpx
import pytest

from auto_coder import automation_engine, pr_processor
from auto_coder.automation_config import AutomationConfig, EmptyPRResult
from auto_coder.automation_engine import AutomationEngine
from auto_coder.cloud_run import CloudRun, CloudRunRepository
from auto_coder.codex_observation import CodexObservationService, ObservationBinding, PullRequestPresence
from auto_coder.codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository, resolve_codex_pr_origin
from auto_coder.codex_pr_recovery import CodexPRRecoveryMonitor, CodexPRRecoveryStore, RecoveryOutcome
from auto_coder.codex_wham_client import WhamTask, WhamTurn
from auto_coder.dashboard_detail import evidence_rows
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.execution_trace import TraceCollector, get_trace_collector
from auto_coder.github_request_governor import GitHubRequestDeferred, GitHubRequestGovernor
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.pr_processor import _pr_automation_decision, evaluate_pr_ingress
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.util.github_request_outcome import DeliveryCertainty, DiagnosticTransport, GitHubApiOutcome, GitHubRequestContext, GitHubRequestError, GitHubRequestOutcome, GitHubResponseMetadata, RequestProvenance, github_http_client
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.issue_execution_support import admitted_cloud_run
from tests.pr_automation_fakes import install_pr_history
from tests.test_controller_issue_pr_auth import RenewableProvider

REPO = "owner/repo"
TASK = "task_e_31440000000000000000000000000000"


class PublishedTask:
    def get_task(self, task_id):
        assert task_id == TASK
        return WhamTask(id=TASK, environment_id="env", current_assistant_turn=WhamTurn(id=f"{TASK}~asst_1", status="completed"), latest_turn_status="completed")

    def follow_up_preflight(self):
        pytest.fail("Published work must never enter a provider send")


@pytest.fixture
def native_pr_records():
    return {}


@pytest.fixture
def managed_app(tmp_path, monkeypatch, native_pr_records):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(GitHubClient, "_instance", None)

    # Any accidental wire request, including a fallback identity, fails locally.
    def no_network(*args, **kwargs):
        pytest.fail("Unexpected network request")

    monkeypatch.setattr("socket.socket.connect", no_network)
    native, run = admitted_cloud_run(CloudRun(REPO, 6106, 0, "codex-cloud", TASK, "codex", "env", "main"))
    provider = RenewableProvider()
    client = GitHubClient(auth_provider=provider, repository=REPO)
    for method in ("invalidate_issue_reads_for_adjudication", "get_issue_dispatch_snapshot_strict", "get_parent_issue_details_strict", "get_direct_sub_issues_strict", "get_blocked_by_strict"):
        monkeypatch.setattr(client, method, getattr(native, method))
    monkeypatch.setattr(client, "api_for", native.api_for)

    def specification_client(repository, **kwargs):
        assert repository == run.specification_repository
        return native

    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", specification_client)
    from auto_coder import managed_implementation_handoff

    require_receipt = managed_implementation_handoff.require_cloud_issue_receipt

    def verify_receipt(candidate, authority=None):
        assert authority is client
        return require_receipt(candidate, authority)

    monkeypatch.setattr(managed_implementation_handoff, "require_cloud_issue_receipt", verify_receipt)
    metadata = {
        "number": 6107,
        "state": "open",
        "body": "Closes #6106",
        "html_url": f"https://github.com/{REPO}/pull/6107",
        "head": {"ref": run.publication_head_ref, "sha": "d" * 40, "repo": {"full_name": REPO, "id": 1}},
        "base": {"ref": "main", "repo": {"full_name": REPO, "id": 1}},
    }
    reads = []
    native_pr_records[metadata["number"]] = metadata

    def request(method, url, **kwargs):
        assert method == "GET"
        assert kwargs["headers"]["Authorization"].startswith("Bearer installation-")
        reads.append(url)
        path = httpx.URL(url).path
        if path == f"/repos/{REPO}/issues/6106/timeline":
            payload = []
        elif path == f"/repos/{REPO}/pulls":
            payload = list(native_pr_records.values())
        else:
            prefix = f"/repos/{REPO}/pulls/"
            assert path.startswith(prefix)
            number = int(path[len(prefix) :])
            assert number in native_pr_records
            payload = native_pr_records[number]
            assert payload["number"] == number
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", request)
    install_pr_history(client, metadata["head"]["sha"])
    runs = CloudRunRepository(REPO)
    assert runs.save(run)
    return client, native, run, runs, metadata, reads


@pytest.mark.parametrize("proof", ["task-url", "retained-head"])
def test_strict_normalized_pr_ingress_preserves_managed_attribution(managed_app, proof):
    """The durable worker's strict snapshot must survive its actual formatter."""
    client, _, run, _, metadata, reads = managed_app
    if proof == "task-url":
        metadata["body"] += f"\nhttps://chatgpt.com/remote/{TASK}"
    pr = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, 6107))

    decision = evaluate_pr_ingress(client, REPO, pr, refresh_metadata=False)

    assert decision.allow_ordinary_processing
    assert pr["_verified_codex_pr_origin"] == TASK
    assert pr["_verified_pr_origin"] == f"codex-cloud:{TASK}"
    attributed = CodexPrAttributionRepository(REPO).get(6107)
    assert attributed.disposition is AttributionDisposition.VERIFIED
    assert (attributed.origin.issue_number, attributed.origin.launch_identity, attributed.origin.task_id) == (6106, run.launch_identity, TASK)
    assert attributed.origin.evidence == ("authoritative-pr-task-url+closing-reference" if proof == "task-url" else "retained-publication-intent+closing-reference")
    assert WorkflowPrBindingRepository(REPO).get_by_pr(6107).disposition is WorkflowBindingDisposition.CONFIRMED
    assert pr["head"] == {"ref": run.publication_head_ref, "sha": "d" * 40, "repo": {"full_name": REPO}}
    assert pr["base"] == {"ref": "main", "sha": None, "repo": {"full_name": REPO}}
    assert reads == [f"https://api.github.com/repos/{REPO}/pulls/6107"]


@pytest.mark.asyncio
@pytest.mark.parametrize("current_evidence", ["503", "429", "429-default", "403-primary", "403-secondary", "403-message", "403", "401", "unknown", "conflict", "missing-proof", "missing-receipt", "untyped"])
async def test_durable_worker_revalidates_managed_codex_source(managed_app, native_pr_records, monkeypatch, tmp_path, current_evidence):
    client, native, run, runs, metadata, _ = managed_app
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    monkeypatch.setattr(TraceCollector, "_instance", None)
    metadata["user"] = {"login": "fixture-author", "id": 71001}
    engine = AutomationEngine(client, AutomationConfig(cloud_mode=False, pr_allowlist=[71001]))
    store = CodexPrAttributionRepository(REPO)
    number = 6107
    if current_evidence == "unknown":
        number = 6117
        metadata.update(number=number, body="", html_url=f"https://github.com/{REPO}/pull/{number}")
        native_pr_records[number] = native_pr_records.pop(6107)
        metadata["head"]["ref"] = "unattributed-topic"
    else:
        control = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, number))
        assert evaluate_pr_ingress(client, REPO, control, refresh_metadata=False).allow_ordinary_processing
        assert control["_verified_codex_pr_origin"] == TASK
    retained_origin = store.get(number)
    retained_role = WorkflowPrBindingRepository(REPO).get_by_pr(number)
    identity = EntityIdentity(REPO, "pr", number)

    completed = []
    next_checks = []
    failed_reads = []
    complete = engine.invalidations.complete_with_outcome

    def acknowledge(claim):
        completed.append((claim.identity, claim.generation))
        return complete(claim)

    def next_check(repository, pr):
        next_checks.append((repository, pr["number"], pr.get("_verified_codex_pr_origin")))
        # Candidate creation already checked the author. Revoke only at
        # adjudication so the second real admission check stops processing.
        engine.config.PR_ALLOWLIST = []

    monkeypatch.setattr(engine.invalidations, "complete_with_outcome", acknowledge)
    monkeypatch.setattr(engine, "refresh_review_adjudications", next_check)
    assert engine._is_pr_author_allowed(client.get_pr_details(metadata))

    source_read = native.get_issue_dispatch_snapshot_strict
    retryable = current_evidence in {"503", "429", "429-default", "403-primary", "403-secondary", "403-message"}
    failure_status = int(current_evidence.split("-")[0]) if retryable or current_evidence in {"403", "401"} else None
    status = failure_status
    reset_at = time.time() + 180
    headers = {"Retry-After": "90"} if current_evidence in {"503", "429", "403-secondary"} else {}
    if current_evidence == "403-primary":
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset_at)}
    message = "You have exceeded a secondary rate limit" if current_evidence == "403-message" else "fixture response"
    minimum_wait = 90 if headers.get("Retry-After") else 60

    def source_response(request):
        assert request.method == "GET"
        assert request.url.path == f"/repos/{REPO}/issues/6106"
        failed_reads.append(status)
        return httpx.Response(status, request=request, headers=headers, json={"message": message})

    governor = engine.github_request_governor
    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda *_, **__: httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(source_response), admission_hook=governor.admit, observation_hook=governor.observe)))

    def read_issue(repository, issue, **kwargs):
        assert (repository, issue) == (REPO, 6106)
        if status is not None:
            return client._get_issue_dispatch_snapshot_strict(repository, issue, **kwargs)
        if current_evidence == "untyped":
            raise ValueError("HTTP 503")
        return source_read(repository, issue, **kwargs)

    if current_evidence == "conflict":
        metadata["body"] += f"\nhttps://chatgpt.com/remote/{TASK} https://chatgpt.com/remote/task_e_conflict"
    elif current_evidence == "missing-proof":
        metadata["body"] = ""
    elif current_evidence == "missing-receipt":
        assert runs.save(replace(run, implementation_incarnation=""))
    monkeypatch.setattr(client, "get_issue_dispatch_snapshot_strict", read_issue)

    async def wait_until(condition):
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.005)

    consumer = None
    worker = asyncio.create_task(engine._worker_loop(REPO, 0))
    try:
        started = time.time()
        assert engine.invalidations.invalidate(identity)
        await engine._enqueue_pending_invalidations(REPO)
        if retryable:
            await wait_until(lambda: engine.invalidations.get_deferred(identity) is not None)
            retained = engine.invalidations.get_deferred(identity)
            assert retained.generation == 1
            assert retained.reason == f"Managed source Issue read failed: HTTP {failure_status}"
            assert retained.api_origin == "pr-processing-cycle"
            assert retained.retry_not_before >= started + minimum_wait
            if current_evidence == "403-primary":
                assert retained.retry_not_before == reset_at
            assert engine.invalidations.pending_count(REPO) == 1
            assert engine.invalidations.claim(REPO) is None
            assert completed == next_checks == []
            assert failed_reads == [failure_status]
            assert store.get(number) == retained_origin
            assert WorkflowPrBindingRepository(REPO).get_by_pr(number) == retained_role
            if failure_status in {403, 429}:
                context = GitHubRequestContext("probe", "probe", "test", "https://api.github.com", "GET", "read", f"/repos/{REPO}/issues/{{id}}", REPO, "6106")
                with pytest.raises(GitHubRequestDeferred) as deferred:
                    governor.admit(context)
                assert deferred.value.reason == "rate_limit_cooldown"
                if current_evidence == "403-primary":
                    assert deferred.value.retry_at == pytest.approx(reset_at, abs=0.05)
                assert deferred.value.retry_at >= started + minimum_wait

            status = None
            monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: retained.retry_not_before)
            consumer = asyncio.create_task(engine._invalidation_loop(REPO))
            await wait_until(lambda: engine.invalidations.pending_count(REPO) == 0)
            assert next_checks == [(REPO, number, TASK)]
            assert failed_reads == [failure_status]
        else:
            await wait_until(lambda: bool(completed))
            assert next_checks == ([(REPO, number, None)] if current_evidence == "unknown" else [])
        assert completed == [(identity, 1)]
        assert engine.invalidations.get_deferred(identity) is None
        assert store.get(number) == retained_origin
        assert WorkflowPrBindingRepository(REPO).get_by_pr(number) == retained_role

        events = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=number).events
        retries = [event for event in events if event.stage_id == "pr.codex-origin-revalidation" and event.kind == "stage-result"]
        if retryable:
            assert len(retries) == 1
            assert retries[0].outcome == "deferred"
            assert retries[0].facts["reason"] == retained.reason
            assert retries[0].facts["http_status"] == failure_status
            assert retries[0].facts["retry_not_before"] == retained.retry_not_before
            (row,) = evidence_rows(retries)
            assert row["outcome"] == "deferred"
            assert row["facts"].splitlines() == [f"http_status: {failure_status}", f"pr_number: {number}", f"reason: {retained.reason}", f"retry_not_before: {retained.retry_not_before}"]
        elif current_evidence == "unknown":
            assert retries == []
            assert not any(event.stage_id == "pr.origin-validation" for event in events)
        else:
            assert retries == []
            fence = [event for event in events if event.stage_id == "pr.origin-validation" and event.kind == "stage-result"]
            assert len(fence) == 1
            assert fence[0].outcome == "deferred"
            expected_reason = {
                "403": "403",
                "401": "401",
                "conflict": "incompatible qualifying accepted-task origins",
                "missing-proof": "Current PR evidence does not match the retained Codex publication",
                "missing-receipt": "no adopted specification and admitted execution",
                "untyped": "HTTP 503",
            }[current_evidence]
            assert expected_reason in fence[0].facts["reason"]
    finally:
        worker.cancel()
        if consumer is not None:
            consumer.cancel()
        await asyncio.gather(*(task for task in (worker, consumer) if task is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_durable_worker_early_wake_retains_generation_until_governor_allows_http(managed_app, monkeypatch, tmp_path):
    client, _, _, _, metadata, _ = managed_app
    metadata["user"] = {"login": "fixture-author", "id": 71001}
    epoch = 1_800_000_000.0
    elapsed = 0.0
    governor = GitHubRequestGovernor(monotonic=lambda: elapsed, wall_time=lambda: epoch + elapsed, store_path=tmp_path / "governor.sqlite3")
    monkeypatch.setattr(automation_engine, "GitHubRequestGovernor", lambda: governor)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: epoch + elapsed)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    monkeypatch.setattr(TraceCollector, "_instance", None)
    engine = AutomationEngine(client, AutomationConfig(cloud_mode=False))
    number = metadata["number"]
    control = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, number))
    assert evaluate_pr_ingress(client, REPO, control, refresh_metadata=False).allow_ordinary_processing
    origins = CodexPrAttributionRepository(REPO)
    roles = WorkflowPrBindingRepository(REPO)
    retained_origin = origins.get(number)
    retained_role = roles.get_by_pr(number)
    assert retained_origin.disposition is AttributionDisposition.VERIFIED
    assert retained_role.disposition is WorkflowBindingDisposition.CONFIRMED
    sends = []
    refusals = []
    status = 403

    def respond(request):
        assert request.method == "GET"
        assert request.url.path == f"/repos/{REPO}/pulls/{number}"
        assert request.headers["Authorization"].startswith("Bearer installation-")
        sends.append(status)
        payload = {"message": "You have exceeded a secondary rate limit"} if status == 403 else metadata
        return httpx.Response(status, request=request, json=payload)

    def strict_request(method, url, **kwargs):
        with github_http_client(subsystem="controller-strict", transport=httpx.MockTransport(respond)) as wire:
            try:
                return wire.request(method, url, **kwargs)
            except GitHubRequestDeferred as deferred:
                refusals.append(deferred)
                raise

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", strict_request)
    with pytest.raises(httpx.HTTPStatusError):
        client.get_pull_request_metadata_strict(REPO, number)
    assert sends == [403]
    status = 200

    identity = EntityIdentity(REPO, "pr", number)
    assert engine.invalidations.invalidate(identity)
    claim = engine.invalidations.claim(REPO)
    assert claim is not None
    assert engine.invalidations.begin_processing(claim)
    # Model the independent queue hint landing 2 ms before the shared cooldown.
    initial = engine.invalidations.defer(claim, "Managed source Issue read failed: HTTP 403", epoch + 59.998, "pr-processing-cycle")
    assert initial.generation == 1
    assert engine.invalidations.claim(REPO) is None
    completed = []
    next_checks = []
    complete = engine.invalidations.complete_with_outcome

    def acknowledge(claim):
        completed.append((claim.identity, claim.generation))
        return complete(claim)

    def next_check(repository, pr):
        next_checks.append((repository, pr["number"], pr.get("_verified_codex_pr_origin")))

    monkeypatch.setattr(engine.invalidations, "complete_with_outcome", acknowledge)
    monkeypatch.setattr(engine, "refresh_review_adjudications", next_check)
    monkeypatch.setattr(engine, "_is_pr_author_allowed", lambda pr: "_verified_codex_pr_origin" not in pr)
    worker = asyncio.create_task(engine._worker_loop(REPO, 0))
    try:
        elapsed = 59.998
        await engine._enqueue_pending_invalidations(REPO)
        async with asyncio.timeout(5):
            await engine.queue.join()
        assert sends == [403]
        (refused,) = refusals
        assert refused.reason == "rate_limit_cooldown"
        assert refused.outcome.classification is GitHubApiOutcome.REFUSED
        assert refused.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT
        assert refused.retry_at == epoch + 60
        retained = engine.invalidations.get_deferred(identity)
        assert retained is not None
        assert (retained.identity, retained.generation) == (identity, initial.generation)
        assert retained.reason == refused.reason
        assert retained.api_origin == "https://api.github.com"
        assert retained.retry_not_before >= refused.retry_at
        assert engine.invalidations.pending_count(REPO) == 1
        assert engine.invalidations.claim(REPO) is None
        assert completed == next_checks == []
        assert origins.get(number) == retained_origin
        assert roles.get_by_pr(number) == retained_role

        elapsed = retained.retry_not_before - epoch + 0.001
        await engine._enqueue_pending_invalidations(REPO)
        async with asyncio.timeout(5):
            await engine.queue.join()
        # Verify a real refresh and one downstream admission, without freezing
        # the number of metadata reads performed by that admission.
        assert 200 in sends
        sends_after_resume = sends.copy()
        assert len(refusals) == 1
        assert next_checks == [(REPO, number, TASK)]
        assert completed == [(identity, 1)]
        assert engine.invalidations.pending_count(REPO) == 0
        assert engine.invalidations.get_deferred(identity) is None
        assert origins.get(number) == retained_origin
        assert roles.get_by_pr(number) == retained_role
        await engine._enqueue_pending_invalidations(REPO)
        assert engine.queue.empty()
        assert sends == sends_after_resume
        assert completed == [(identity, 1)]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("typed", [False, True], ids=["raw-http", "typed-outcome"])
@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/repos/owner/repo/issues/6106"),
        ("GET", "/repos/owner/repo/issues/6108"),
        ("GET", "/repos/other/repo/issues/6106"),
        ("GET", "/repos/owner/repo/issues/6106/comments"),
        ("POST", "/repos/owner/repo/issues/6106"),
    ],
)
def test_managed_source_throttle_requires_exact_native_read(managed_app, monkeypatch, typed, method, path):
    client, _, _, runs, metadata, _ = managed_app
    bindings = CodexPrAttributionRepository(REPO)
    healthy = resolve_codex_pr_origin(REPO, metadata, runs, bindings, github_client=client)
    assert healthy.disposition is AttributionDisposition.VERIFIED
    if typed:
        parts = path.split("/")
        repository = "/".join(parts[2:4])
        context = GitHubRequestContext("read", "read", "test", "https://api.github.com", method, "read", path.replace("6106", "{id}").replace("6108", "{id}"), repository, parts[5])
        error = GitHubRequestError(GitHubRequestOutcome(context, 429, GitHubApiOutcome.THROTTLED, RequestProvenance.NETWORK, DeliveryCertainty.HTTP_RESPONSE_RECEIVED, GitHubResponseMetadata(retry_after_seconds=90), 1.0))
    else:
        request = httpx.Request(method, f"https://api.github.com{path}")
        response = httpx.Response(429, request=request, headers={"Retry-After": "90"})
        error = httpx.HTTPStatusError("fixture throttle", request=request, response=response)

    def unavailable(*_, **__):
        raise error

    monkeypatch.setattr(client, "get_issue_dispatch_snapshot_strict", unavailable)
    result = resolve_codex_pr_origin(REPO, metadata, runs, bindings, github_client=client)
    assert result.disposition is AttributionDisposition.UNAVAILABLE
    assert result.managed_revalidation
    if method == "GET" and path == f"/repos/{REPO}/issues/6106":
        assert result.source_read_retry.status == 429
        assert result.source_read_retry.retry_after_seconds == 90
    else:
        assert result.source_read_retry is None
    assert bindings.get(metadata["number"]) == healthy


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_status", [503, 429, 403])
async def test_second_processor_source_read_retains_durable_pr_wake(managed_app, monkeypatch, tmp_path, failed_status):
    client, native, _, _, metadata, _ = managed_app
    metadata["user"] = {"login": "contributor", "id": 1}
    number = metadata["number"]
    initial = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, number))
    assert evaluate_pr_ingress(client, REPO, initial, refresh_metadata=False).allow_ordinary_processing

    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "invalidations.sqlite3"))
    monkeypatch.setattr(TraceCollector, "_instance", None)
    engine = AutomationEngine(client, AutomationConfig(cloud_mode=False))
    monkeypatch.setattr(engine, "_is_pr_author_allowed", lambda _: True)
    monkeypatch.setattr(engine, "refresh_review_adjudications", lambda *_: None)
    monkeypatch.setattr(client, "get_pull_request", client.get_pull_request_metadata_strict)
    monkeypatch.setattr(ImplementationSlotRepository, "resolve_owner", lambda *_: ImplementationOwner("pr", number))
    monkeypatch.setattr(automation_engine, "LabelManager", lambda *_, **__: nullcontext(True))

    empty_checks = []
    effects = []

    def nonempty_at_outer_gate(*_):
        empty_checks.append(number)
        if len(empty_checks) != 1:
            effects.append("inner empty-PR check")
            pytest.fail("the inner empty-PR check must remain fenced")
        return EmptyPRResult()

    def unexpected_effect(*_, **__):
        effects.append("PR or provider effect")
        pytest.fail("the failed source read must fence all subsequent effects")

    monkeypatch.setattr(pr_processor, "_close_empty_pr", nonempty_at_outer_gate)
    monkeypatch.setattr(pr_processor, "_link_codex_cloud_pr_to_issue", unexpected_effect)
    monkeypatch.setattr(pr_processor, "_link_supported_provider_pr_to_issue", unexpected_effect)
    monkeypatch.setattr(pr_processor, "LabelManager", unexpected_effect)
    monkeypatch.setattr(client, "close_pr", unexpected_effect)

    source_responses = []

    def read_issue(repository, issue, **kwargs):
        assert (repository, issue) == (REPO, 6106)
        if kwargs.get("fresh"):
            # Each provider ownership check reads only its source identity.
            status = failed_status if len(source_responses) == 3 else 200
            source_responses.append(status)
            if status == failed_status:
                request = httpx.Request("GET", f"https://api.github.com/repos/{repository}/issues/{issue}")
                httpx.Response(status, request=request, headers={"Retry-After": "95"}).raise_for_status()
        return native.get_issue_dispatch_snapshot_strict(repository, issue, **kwargs)

    monkeypatch.setattr(client, "get_issue_dispatch_snapshot_strict", read_issue)
    completions = []
    complete = engine.invalidations.complete_with_outcome

    def acknowledge(claim):
        completions.append(claim.identity)
        return complete(claim)

    monkeypatch.setattr(engine.invalidations, "complete_with_outcome", acknowledge)
    identity = EntityIdentity(REPO, "pr", number)
    started = time.time()
    assert engine.invalidations.invalidate(identity)
    await engine._enqueue_pending_invalidations(REPO)
    worker = asyncio.create_task(engine._worker_loop(REPO, 0))
    try:
        async with asyncio.timeout(5):
            await engine.queue.join()
        assert source_responses == [200, 200, 200, failed_status]
        assert empty_checks == [number]
        assert effects == completions == []
        retained = engine.invalidations.get_deferred(identity)
        assert retained is not None
        assert retained.generation == 1
        assert retained.reason == f"Managed source Issue read failed: HTTP {failed_status}"
        assert retained.retry_not_before >= started + 95
        assert engine.invalidations.pending_count(REPO) == 1
        assert engine.invalidations.claim(REPO) is None
        events = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=number).events
        (retry,) = [event for event in events if event.stage_id == "pr.codex-origin-revalidation"]
        assert retry.facts["reason"] == retained.reason
        assert retry.facts["retry_not_before"] == retained.retry_not_before
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,headers,ownership",
    [
        (503, {"Retry-After": "90"}, "accepted"),
        (429, {"Retry-After": "90"}, "accepted"),
        (403, {"Retry-After": "90"}, "accepted"),
        (401, {}, "accepted"),
        (403, {}, "accepted"),
        (503, {"Retry-After": "90"}, "unaccepted"),
        (503, {"Retry-After": "90"}, "conflicting"),
    ],
)
async def test_native_worker_revalidation_without_retired_history(managed_app, monkeypatch, tmp_path, status, headers, ownership):
    client, native, run, runs, metadata, _ = managed_app
    metadata["user"] = {"login": "fixture-author", "id": 71001}
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "independent.sqlite3"))
    monkeypatch.setattr(TraceCollector, "_instance", None)
    config = AutomationConfig(cloud_mode=False, pr_allowlist=[71001])
    engine = AutomationEngine(client, config)
    assert engine._is_pr_author_allowed(client.get_pr_details(metadata))
    wall = time.time
    monotonic = time.monotonic
    offset = 0.0
    governor = engine.github_request_governor
    monkeypatch.setattr(governor, "_wall_time", lambda: wall() + offset)
    monkeypatch.setattr(governor, "_monotonic", lambda: monotonic() + offset)
    monkeypatch.setattr("auto_coder.entity_invalidation.time.time", lambda: wall() + offset)
    response_status = 200
    sends = []

    def respond(request):
        assert request.method == "GET"
        assert request.url.path == f"/repos/{REPO}/issues/6106"
        sends.append(response_status)
        payload = native.get_issue_dispatch_snapshot_strict(REPO, 6106)
        return httpx.Response(response_status, request=request, headers=headers if response_status != 200 else {}, json=payload)

    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda *_, **__: httpx.Client(transport=DiagnosticTransport(httpx.MockTransport(respond), admission_hook=governor.admit, observation_hook=governor.observe)))
    monkeypatch.setattr(client, "get_issue_dispatch_snapshot_strict", client._get_issue_dispatch_snapshot_strict)
    bindings = CodexPrAttributionRepository(REPO)
    baseline = resolve_codex_pr_origin(REPO, metadata, runs, bindings, github_client=client)
    assert baseline.disposition is AttributionDisposition.VERIFIED
    sends.clear()
    if ownership == "unaccepted":
        assert runs.save(replace(run, submission_outcome="indeterminate"))
    elif ownership == "conflicting":
        metadata["body"] += f"\nhttps://chatgpt.com/remote/{TASK} https://chatgpt.com/remote/task_e_competing"
    effects = []
    next_checks = []
    acknowledgements = []
    complete = engine.invalidations.complete_with_outcome

    def acknowledge(claim):
        acknowledgements.append(claim.identity)
        return complete(claim)

    monkeypatch.setattr(engine.invalidations, "complete_with_outcome", acknowledge)

    def effect(*_, **__):
        effects.append("external effect")
        pytest.fail("Unexpected external effect")

    def next_check(repository, observed):
        assert observed["_verified_codex_pr_origin"] == TASK
        next_checks.append((repository, observed["number"]))
        # Exercise the real next author check, which now observes revocation.
        config.PR_ALLOWLIST = []

    monkeypatch.setattr(client, "close_pr", effect)
    monkeypatch.setattr(pr_processor, "_close_empty_pr", effect)
    monkeypatch.setattr(pr_processor, "LabelManager", effect)
    monkeypatch.setattr(engine, "refresh_review_adjudications", next_check)
    response_status = status
    identity = EntityIdentity(REPO, "pr", metadata["number"])
    assert engine.invalidations.invalidate(identity)
    await engine._enqueue_pending_invalidations(REPO)
    worker = asyncio.create_task(engine._worker_loop(REPO, 0))
    consumer = None
    try:
        async with asyncio.timeout(5):
            await engine.queue.join()
        retryable = ownership == "accepted" and (status in (503, 429) or bool(headers))
        assert sends == ([] if ownership in {"unaccepted", "conflicting"} else [status])
        assert next_checks == effects == []
        events = get_trace_collector().get_snapshot(repository=REPO, item_type="pr", item_number=identity.number).events
        retries = [event for event in events if event.stage_id == "pr.codex-origin-revalidation" and event.kind == "stage-result"]
        if retryable:
            retained = engine.invalidations.get_deferred(identity)
            assert retained is not None
            assert acknowledgements == []
            assert retained.retry_not_before >= wall() + 89
            assert retained.reason == f"Managed source Issue read failed: HTTP {status}"
            assert engine.invalidations.pending_count(REPO) == 1
            assert len(retries) == 1
            assert retries[0].outcome == "deferred"
            assert retries[0].facts["http_status"] == status
            assert retries[0].facts["retry_not_before"] == retained.retry_not_before
            assert evidence_rows(retries)[0]["outcome"] == "deferred"
            assert engine.invalidations.claim(REPO) is None
            response_status = 200
            offset = retained.retry_not_before - wall() + 1
            consumer = asyncio.create_task(engine._invalidation_loop(REPO))
            async with asyncio.timeout(5):
                while engine.invalidations.pending_count(REPO):
                    await asyncio.sleep(0.005)
            assert next_checks == [(REPO, metadata["number"])]
            assert sends == [status, 200]
        else:
            assert retries == []
        assert acknowledgements == [identity]
        assert engine.invalidations.pending_count(REPO) == 0
        assert engine.invalidations.get_deferred(identity) is None
        assert bindings.get(metadata["number"]) == baseline
        assert effects == []
    finally:
        worker.cancel()
        if consumer is not None:
            consumer.cancel()
        await asyncio.gather(*(task for task in (worker, consumer) if task is not None), return_exceptions=True)


@pytest.mark.parametrize("side", ["head", "base"])
@pytest.mark.parametrize("coordinate", ["missing-repo", "deleted-repo", "missing-name", "empty-name", "mismatched-repo"])
def test_strict_normalized_pr_ingress_rejects_missing_or_conflicting_repository(managed_app, side, coordinate):
    client, _, _, runs, metadata, reads = managed_app
    # A supported task URL cannot replace the native publication coordinates.
    metadata["body"] += f"\nhttps://chatgpt.com/remote/{TASK}"
    if coordinate == "missing-repo":
        del metadata[side]["repo"]
    elif coordinate == "deleted-repo":
        metadata[side]["repo"] = None
    elif coordinate == "missing-name":
        del metadata[side]["repo"]["full_name"]
    else:
        metadata[side]["repo"]["full_name"] = "other/repo" if coordinate == "mismatched-repo" else ""
    pr = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, 6107))

    decision = evaluate_pr_ingress(client, REPO, pr, refresh_metadata=False)

    assert not decision.allow_ordinary_processing
    assert "_verified_codex_pr_origin" not in pr
    assert "_verified_pr_origin" not in pr
    bindings = CodexPrAttributionRepository(REPO)
    result = resolve_codex_pr_origin(REPO, pr, runs, bindings, github_client=client)
    expected = AttributionDisposition.CONFLICT if coordinate == "mismatched-repo" else AttributionDisposition.UNAVAILABLE
    assert result.disposition is expected
    assert bindings.get(6107).disposition is AttributionDisposition.UNRESOLVED
    assert WorkflowPrBindingRepository(REPO).get_by_pr(6107).disposition is WorkflowBindingDisposition.NOT_FOUND
    assert reads == [f"https://api.github.com/repos/{REPO}/pulls/6107"]


@pytest.mark.asyncio
async def test_app_observer_hands_off_exact_native_role_once_across_restart(managed_app, native_pr_records, tmp_path):
    client, _, run, runs, metadata, reads = managed_app
    ledger = WorkflowPrBindingRepository(REPO)
    pending = ledger.get_active(6106, WorkflowPrPurpose.IMPLEMENTATION)
    assert pending.disposition is WorkflowBindingDisposition.RESERVED
    handed_off = []

    async def enqueue(number):
        contract = ManagedImplementationContracts(client).resolve_pr(REPO, number)
        assert contract.binding.binding_id == pending.binding.binding_id
        handed_off.append(number)
        return True

    store = CodexPRRecoveryStore(tmp_path / "recovery.sqlite3")

    def monitor():
        return CodexPRRecoveryMonitor(CloudRunRepository(REPO), CodexObservationService(client, CloudRunRepository(REPO), PublishedTask()), PublishedTask(), CodexPRRecoveryStore(store.path), enqueue, retirement_accounting=False)

    recovery = monitor()
    await asyncio.wait_for(recovery.tick(asyncio.Event()), timeout=5)
    record = store.get(REPO, TASK)
    assert record is not None
    assert (record.state, record.pr_number, record.handoff_complete) == (RecoveryOutcome.PR_OBSERVED, 6107, True)
    assert handed_off == [6107]
    confirmed = ledger.get_by_pr(6107)
    assert confirmed.disposition is WorkflowBindingDisposition.CONFIRMED
    assert confirmed.binding.binding_id == pending.binding.binding_id
    attributed = CodexPrAttributionRepository(REPO).get(6107)
    assert attributed.disposition is AttributionDisposition.VERIFIED
    assert (attributed.origin.issue_number, attributed.origin.attempt, attributed.origin.launch_identity, attributed.origin.task_id) == (6106, 0, run.launch_identity, TASK)

    # Fresh and restarted observations reuse the same edge; recovery is complete.
    observation = CodexObservationService(client, runs, PublishedTask()).observe(run)
    assert (observation.pull_request.presence, observation.pull_request.number, observation.errors) == (PullRequestPresence.PR_PRESENT, 6107, ())
    assert CodexPrAttributionRepository(REPO).get(6107) == attributed
    assert ledger.get_by_pr(6107) == confirmed
    count = len(reads)
    recovery._next_due.clear()
    await asyncio.wait_for(recovery.tick(asyncio.Event()), timeout=5)
    await asyncio.wait_for(monitor().tick(asyncio.Event()), timeout=5)
    assert len(reads) == count
    assert handed_off == [6107]

    # Replaying the same publication proof on another native PR cannot bind it.
    replay_metadata = deepcopy(metadata)
    replay_metadata.update(number=6108, html_url=f"https://github.com/{REPO}/pull/6108")
    native_pr_records[6108] = replay_metadata
    replay = CodexObservationService(client, runs, PublishedTask())._observe_pr(ObservationBinding.from_run(run))
    assert replay.presence is PullRequestPresence.AMBIGUOUS
    assert ledger.get_by_pr(6108).disposition is WorkflowBindingDisposition.NOT_FOUND
    assert CodexPrAttributionRepository(REPO).get(6108).disposition is AttributionDisposition.UNRESOLVED
    assert CodexPrAttributionRepository(REPO).get(6107) == attributed
    assert ledger.get_by_pr(6107) == confirmed
    assert native_pr_records[6107] == metadata
    assert metadata["number"] == 6107
    assert {f"https://api.github.com/repos/{REPO}/pulls/{number}" for number in (6107, 6108)} <= set(reads)
    await asyncio.wait_for(monitor().tick(asyncio.Event()), timeout=5)
    assert handed_off == [6107]


@pytest.mark.parametrize("denial", ["wrong-authority", "unavailable-authority", "head", "base", "attempt", "launch", "incarnation", "adoption", "missing-role"])
def test_app_observer_cannot_bind_unowned_publication(managed_app, denial):
    client, native, run, runs, metadata, _ = managed_app
    ledger = WorkflowPrBindingRepository(REPO)
    pending = ledger.get_active(6106, WorkflowPrPurpose.IMPLEMENTATION)
    if denial == "wrong-authority":
        native.issues[6106]["id"] += 1
    elif denial == "unavailable-authority":
        native.offline.add(6106)
    elif denial in {"head", "base"}:
        metadata[denial]["ref"] = "different-branch"
        # Even the real task URL cannot override the retained branch.
        metadata["body"] += f"\nhttps://chatgpt.com/remote/{TASK}"
    elif denial == "missing-role":
        assert ledger.retire(pending.binding.binding_id).disposition is WorkflowBindingDisposition.CONFIRMED
    else:
        field = {"attempt": "implementation_attempt", "launch": "launch_identity", "incarnation": "implementation_incarnation", "adoption": "adoption_id"}[denial]
        run = replace(run, **{field: "wrong-identity"})
        assert runs.save(run)

    for _ in range(2):
        service = CodexObservationService(client, CloudRunRepository(REPO), PublishedTask())
        observed = service._observe_pr(ObservationBinding.from_run(run))
        assert observed.presence is PullRequestPresence.AMBIGUOUS
        assert observed.number is None
        assert ledger.get_by_pr(6107).disposition is WorkflowBindingDisposition.NOT_FOUND
        assert CodexPrAttributionRepository(REPO).get(6107).disposition is AttributionDisposition.UNRESOLVED


def test_normal_pr_gate_recovers_pending_codex_role_with_bound_app(managed_app):
    client, _, _, _, _, reads = managed_app
    ledger = WorkflowPrBindingRepository(REPO)
    pending = ledger.get_active(6106, WorkflowPrPurpose.IMPLEMENTATION)
    assert pending.disposition is WorkflowBindingDisposition.RESERVED
    decision = _pr_automation_decision(client, REPO, 6107)
    assert decision.allowed, decision.reason
    assert ledger.get_by_pr(6107).binding.binding_id == pending.binding.binding_id
    # Recovery reuses product_role's existing snapshot; resolve_pr then checks
    # the confirmed role against the current native PR as usual.
    assert reads == [f"https://api.github.com/repos/{REPO}/pulls/6107"] * 2
    assert _pr_automation_decision(client, REPO, 6107).allowed


@pytest.mark.parametrize("denial", ["wrong-authority", "unavailable-authority", "missing-receipt", "launch"])
def test_normal_pr_gate_keeps_unowned_codex_role_pending(managed_app, denial):
    client, native, run, runs, _, _ = managed_app
    if denial == "wrong-authority":
        native.issues[6106]["id"] += 1
    elif denial == "unavailable-authority":
        native.offline.add(6106)
    elif denial == "missing-receipt":
        assert runs.save(replace(run, implementation_attempt=""))
    else:
        assert runs.save(replace(run, launch_identity="other-launch"))
    ledger = WorkflowPrBindingRepository(REPO)
    pending = ledger.get_active(6106, WorkflowPrPurpose.IMPLEMENTATION)
    for _ in range(2):
        decision = _pr_automation_decision(client, REPO, 6107)
        assert decision.disposition == "deferred"
        assert "pending Codex product PR role could not be confirmed" in decision.reason
        assert ledger.get_active(6106, WorkflowPrPurpose.IMPLEMENTATION) == pending
        assert ledger.get_by_pr(6107).disposition is WorkflowBindingDisposition.NOT_FOUND
        assert CodexPrAttributionRepository(REPO).get(6107).disposition is AttributionDisposition.UNRESOLVED


@pytest.mark.parametrize("route", ["bookkeeping", "projection", "cloud-origin", "review-routing"])
def test_pr_processor_routes_preserve_exact_app_client(managed_app, monkeypatch, route):
    from auto_coder import pr_processor

    client, _, run, _, metadata, _ = managed_app
    metadata["body"] += f"\nhttps://chatgpt.com/remote/{TASK}"
    if route == "bookkeeping":
        pr_processor._record_pr_attribution(REPO, metadata, client)
        assert metadata["_verified_codex_pr_origin"] == TASK
    elif route == "projection":
        assert pr_processor._link_codex_cloud_pr_to_issue(REPO, metadata, client).status == "present"
    elif route == "cloud-origin":
        provider = object()
        monkeypatch.setattr("auto_coder.codex_cloud_client.CodexCloudClient", lambda **kwargs: provider)
        result = pr_processor._resolve_cloud_task_origin(REPO, metadata, client)
        assert (result.origin.client, result.origin.task_id) == (provider, TASK)
    else:
        metadata["body"] += "\n<!-- auto-coder:local-llm -->"
        result = pr_processor._select_review_repair_route(REPO, metadata, client)
        assert result.disposition is pr_processor.ReviewRepairRouteDisposition.CONFLICT
    origin = CodexPrAttributionRepository(REPO).get(6107)
    assert origin.disposition is AttributionDisposition.VERIFIED
    assert origin.origin.launch_identity == run.launch_identity


@pytest.mark.parametrize("retained", [False, True])
def test_managed_task_with_secondary_reference_defers_at_ingress(managed_app, retained):
    client, _, _, runs, metadata, _ = managed_app
    bindings = CodexPrAttributionRepository(REPO)
    if retained:
        assert resolve_codex_pr_origin(REPO, metadata, runs, bindings, github_client=client).disposition is AttributionDisposition.VERIFIED
    before = bindings.get(6107)
    metadata["body"] += f"\nhttps://chatgpt.com/remote/{TASK} https://chatgpt.com/remote/task_e_Secondary"
    observed = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, 6107))
    decision = evaluate_pr_ingress(client, REPO, observed, refresh_metadata=False)
    assert not decision.allow_ordinary_processing
    assert decision.reason == "incompatible qualifying accepted-task origins"
    assert "_verified_pr_origin" not in observed
    assert bindings.get(6107) == before


@pytest.mark.parametrize("case", ["pending-inventory", "confirmed-inventory", "linked", "source", "missing-proof", "partial", "missing-role"])
def test_managed_ingress_requires_current_evidence(managed_app, monkeypatch, case):
    client, native, run, runs, metadata, _ = managed_app
    metadata["user"] = {"login": "alice"}
    bindings = CodexPrAttributionRepository(REPO)
    if case not in {"pending-inventory", "missing-role", "partial"}:
        assert resolve_codex_pr_origin(REPO, metadata, runs, bindings, github_client=client).disposition is AttributionDisposition.VERIFIED
    before = bindings.get(6107)
    failures = []

    def offline(*args):
        failures.append(args)
        raise OSError("offline optional history")

    if case.endswith("inventory"):
        monkeypatch.setattr(CloudRunRepository, "list_codex_attribution_runs", offline)
    elif case == "linked":
        monkeypatch.setattr(CloudRunRepository, "list_for_issue", offline)
    elif case == "source":
        native.offline.add(6106)
    elif case == "missing-proof":
        metadata["body"] = "No closing relationship"
    elif case == "partial":
        assert runs.save(replace(run, adoption_id=""))
    elif case == "missing-role":
        ledger = WorkflowPrBindingRepository(REPO)
        pending = ledger.get_active(6106, WorkflowPrPurpose.IMPLEMENTATION)
        assert ledger.retire(pending.binding.binding_id).disposition is WorkflowBindingDisposition.CONFIRMED

    observed = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, 6107))
    decision = evaluate_pr_ingress(client, REPO, observed, refresh_metadata=False)
    assert not decision.allow_ordinary_processing, decision
    if case.endswith("inventory") or case == "linked":
        assert failures
        assert "OSError" in decision.reason
    assert "_verified_pr_origin" not in observed
    assert bindings.get(6107) == before


def test_unattributed_candidate_rechecks_author_after_ingress(managed_app, native_pr_records, monkeypatch):
    client, _, _, _, metadata, _ = managed_app
    metadata.update(number=6117, user={"login": "fixture-author", "id": 71001}, body="", html_url=f"https://github.com/{REPO}/pull/6117")
    metadata["head"]["ref"] = "unattributed-topic"
    native_pr_records[6117] = native_pr_records.pop(6107)
    engine = AutomationEngine(client, AutomationConfig(cloud_mode=False, pr_allowlist=[71001]))
    checks = []

    def revoke(repository, pr):
        checks.append((repository, pr["number"], pr.get("_verified_codex_pr_origin")))
        engine.config.PR_ALLOWLIST = []

    monkeypatch.setattr(engine, "refresh_review_adjudications", revoke)
    candidate = engine._create_candidate_from_single(REPO, "pr", 6117, True)
    assert candidate is not None
    result = engine._process_single_candidate(REPO, candidate, origin="durable-invalidation-worker")
    assert checks == [(REPO, 6117, None)]
    assert result.target_reason == "PR author is not in the allowlist"
    assert CodexPrAttributionRepository(REPO).get(6117).disposition is AttributionDisposition.UNRESOLVED
    assert WorkflowPrBindingRepository(REPO).get_by_pr(6117).disposition is WorkflowBindingDisposition.NOT_FOUND


@pytest.mark.parametrize("retained", [False, True])
def test_single_link_cannot_retarget_managed_publication(managed_app, retained):
    client, native, run, runs, metadata, _ = managed_app
    metadata["user"] = {"login": "alice", "id": 71001}
    bindings = CodexPrAttributionRepository(REPO)
    ledger = WorkflowPrBindingRepository(REPO)
    if retained:
        assert resolve_codex_pr_origin(REPO, metadata, runs, bindings, github_client=client).disposition is AttributionDisposition.VERIFIED
    before = bindings.get(6107)
    role = ledger.get_active(6106, WorkflowPrPurpose.IMPLEMENTATION)
    assert role.disposition is (WorkflowBindingDisposition.CONFIRMED if retained else WorkflowBindingDisposition.RESERVED)
    metadata["body"] += f"\nhttps://chatgpt.com/remote/{run.task_id}"
    metadata["head"]["ref"] = "human-topic"
    native.offline.add(6106)
    observed = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, 6107))
    decision = evaluate_pr_ingress(client, REPO, observed, refresh_metadata=False)
    assert decision.allow_ordinary_processing is (not retained)
    assert "_verified_pr_origin" not in observed
    assert pr_processor._resolve_cloud_task_origin(REPO, observed, client).origin is None
    assert bindings.get(6107) == before
    assert ledger.get_active(6106, WorkflowPrPurpose.IMPLEMENTATION) == role
