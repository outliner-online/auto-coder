"""Managed publication recovery keeps the admitted repository's App authority."""

import asyncio
from dataclasses import replace

import httpx
import pytest

from auto_coder.cloud_run import CloudRun, CloudRunRepository
from auto_coder.codex_observation import CodexObservationService, ObservationBinding, PullRequestPresence
from auto_coder.codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository, resolve_codex_pr_origin
from auto_coder.codex_pr_recovery import CodexPRRecoveryMonitor, CodexPRRecoveryStore, RecoveryOutcome
from auto_coder.codex_wham_client import WhamTask, WhamTurn
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.pr_processor import _pr_automation_decision, evaluate_retired_jules_ingress
from auto_coder.speculative_jules_lifecycle import ArtifactClassification, configure_speculative_jules_lifecycle
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.issue_execution_support import admitted_cloud_run
from tests.pr_automation_fakes import install_pr_history
from tests.test_controller_issue_pr_auth import RenewableProvider

REPO = "owner/repo"
TASK = "task_e_6a26c19ac8a88326af83ebfb44b89fe2"


class PublishedTask:
    def get_task(self, task_id):
        assert task_id == TASK
        return WhamTask(id=TASK, environment_id="env", current_assistant_turn=WhamTurn(id=f"{TASK}~asst_1", status="completed"), latest_turn_status="completed")

    def follow_up_preflight(self):
        pytest.fail("Published work must never enter a provider send")


@pytest.fixture
def managed_app(tmp_path, monkeypatch):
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

    def request(method, url, **kwargs):
        assert method == "GET"
        assert kwargs["headers"]["Authorization"].startswith("Bearer installation-")
        reads.append(url)
        path = httpx.URL(url).path
        if path == f"/repos/{REPO}/issues/6106/timeline":
            payload = []
        elif path == f"/repos/{REPO}/pulls":
            payload = [metadata]
        else:
            assert path == f"/repos/{REPO}/pulls/{metadata['number']}"
            payload = metadata
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", request)
    install_pr_history(client, metadata["head"]["sha"])
    runs = CloudRunRepository(REPO)
    assert runs.save(run)
    return client, native, run, runs, metadata, reads


@pytest.fixture
def isolated_retired_lifecycle():
    configure_speculative_jules_lifecycle(None)
    yield
    configure_speculative_jules_lifecycle(None)


@pytest.mark.parametrize("proof", ["task-url", "retained-head"])
def test_strict_normalized_pr_ingress_preserves_managed_attribution(managed_app, isolated_retired_lifecycle, proof):
    """The durable worker's strict snapshot must survive its actual formatter."""
    client, _, run, _, metadata, reads = managed_app
    if proof == "task-url":
        metadata["body"] += f"\nhttps://chatgpt.com/remote/{TASK}"
    pr = client.get_pr_details(client.get_pull_request_metadata_strict(REPO, 6107))

    decision = evaluate_retired_jules_ingress(client, REPO, pr, refresh_metadata=False)

    assert (decision.classification, decision.allow_ordinary_processing) == (ArtifactClassification.LEGACY, True)
    assert pr["_verified_codex_pr_origin"] == TASK
    assert pr["_verified_non_jules_pr_origin"] == f"codex-cloud:{TASK}"
    attributed = CodexPrAttributionRepository(REPO).get(6107)
    assert attributed.disposition is AttributionDisposition.VERIFIED
    assert (attributed.origin.issue_number, attributed.origin.launch_identity, attributed.origin.task_id) == (6106, run.launch_identity, TASK)
    assert attributed.origin.evidence == ("authoritative-pr-task-url+closing-reference" if proof == "task-url" else "retained-publication-intent+closing-reference")
    assert WorkflowPrBindingRepository(REPO).get_by_pr(6107).disposition is WorkflowBindingDisposition.CONFIRMED
    assert pr["head"] == {"ref": run.publication_head_ref, "sha": "d" * 40, "repo": {"full_name": REPO}}
    assert pr["base"] == {"ref": "main", "sha": None, "repo": {"full_name": REPO}}
    assert reads == [f"https://api.github.com/repos/{REPO}/pulls/6107"]


@pytest.mark.parametrize("side", ["head", "base"])
@pytest.mark.parametrize("coordinate", ["missing-repo", "deleted-repo", "missing-name", "empty-name", "mismatched-repo"])
def test_strict_normalized_pr_ingress_rejects_missing_or_conflicting_repository(managed_app, isolated_retired_lifecycle, side, coordinate):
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

    decision = evaluate_retired_jules_ingress(client, REPO, pr, refresh_metadata=False)

    assert (decision.classification, decision.allow_ordinary_processing) == (ArtifactClassification.UNKNOWN, False)
    assert "_verified_codex_pr_origin" not in pr
    assert "_verified_non_jules_pr_origin" not in pr
    bindings = CodexPrAttributionRepository(REPO)
    result = resolve_codex_pr_origin(REPO, pr, runs, bindings, github_client=client)
    expected = AttributionDisposition.CONFLICT if coordinate == "mismatched-repo" else AttributionDisposition.UNAVAILABLE
    assert result.disposition is expected
    assert bindings.get(6107).disposition is AttributionDisposition.UNRESOLVED
    assert WorkflowPrBindingRepository(REPO).get_by_pr(6107).disposition is WorkflowBindingDisposition.NOT_FOUND
    assert reads == [f"https://api.github.com/repos/{REPO}/pulls/6107"]


@pytest.mark.asyncio
async def test_app_observer_hands_off_exact_native_role_once_across_restart(managed_app, tmp_path):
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
    metadata["number"] = 6108
    replay = CodexObservationService(client, runs, PublishedTask())._observe_pr(ObservationBinding.from_run(run))
    assert replay.presence is PullRequestPresence.AMBIGUOUS
    assert ledger.get_by_pr(6108).disposition is WorkflowBindingDisposition.NOT_FOUND
    assert CodexPrAttributionRepository(REPO).get(6108).disposition is AttributionDisposition.UNRESOLVED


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
        pr_processor._record_non_jules_pr_attribution(REPO, metadata, client)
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
