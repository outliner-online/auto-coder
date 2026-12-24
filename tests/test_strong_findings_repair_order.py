"""Strong findings reach correction before another ordinary review is admitted."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.automation_config import PRProcessingOutcome
from auto_coder.effective_decision_application import HANDOFF_DISPATCHED
from auto_coder.pr_processor import TwoTierGateInputs
from tests.test_accepted_finding_bridge import CONTRACT, POLICY, REPO, Env, env  # noqa: F401
from tests.test_effective_decision_pr_flow import ClosureScript, flow_env, make_flow, ordinary_response  # noqa: F401


def configure_gate(flow, monkeypatch):
    monkeypatch.setattr(
        "auto_coder.pr_processor._two_tier_gate_inputs",
        lambda _client, _repo, data: TwoTierGateInputs(flow.gate_inputs.gate, CONTRACT, POLICY, data["head"]["sha"], data["base"]["sha"]),
    )


@pytest.mark.parametrize("origin", ["cloud", "local"])
@pytest.mark.parametrize("gap", [True, False])
@pytest.mark.parametrize("saved_status", ["PASS", None, "NEEDS_TESTS"])
@pytest.mark.parametrize("force", [False, True])
def test_strong_findings_are_repaired_before_same_head_validation(flow_env: Env, monkeypatch: pytest.MonkeyPatch, origin, gap, saved_status, force):
    flow = make_flow(flow_env, monkeypatch, 7521, origin, saved_status=saved_status)
    flow.accept_finding(gap=gap)
    configure_gate(flow, monkeypatch)
    attempts = AdversarialValidationAttemptRepository(REPO)
    before = attempts.latest_sequence(flow.pr, flow.head)

    with patch("auto_coder.pr_processor._record_pr_stage") as stages:
        actions = flow.run(force=force)

    assert flow.model_calls == 0, actions
    assert attempts.latest_sequence(flow.pr, flow.head) == before
    assert flow.handoffs == 1
    assert "finding-a" in flow.handoff_text()
    assert flow.reviews == []
    assert flow.merge.call_count == 0
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    retained = flow.retained()
    assert retained is not None and retained.handoff == HANDOFF_DISPATCHED
    assert retained.status == ("NEEDS_TESTS" if gap else "NEEDS_FIX")
    assert len(retained.blocker_ids) == 1 and retained.handoff_generation == 1
    assert any(call.args[1] == "pr.repair-delegation" and call.args[4].get("effect") == "strong-findings-before-validation" for call in stages.call_args_list)


@pytest.mark.parametrize("route_available", [True, False])
def test_cloud_reentry_waits_for_correction_without_another_review(flow_env: Env, monkeypatch: pytest.MonkeyPatch, route_available):
    flow = make_flow(flow_env, monkeypatch, 7522, "cloud")
    flow.accept_finding()
    flow.origin_available = route_available
    configure_gate(flow, monkeypatch)

    flow.run()
    actions = flow.run(force=True)

    assert flow.model_calls == 0, actions
    assert flow.handoffs == (1 if route_available else 0)
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    assert flow_env.cycle.snapshot(flow.pr).open_findings


def test_completed_same_head_correction_admits_one_combined_review(flow_env: Env, monkeypatch: pytest.MonkeyPatch):
    flow = make_flow(flow_env, monkeypatch, 7523, "cloud", resolve_on_approve=True)
    flow.accept_finding()
    configure_gate(flow, monkeypatch)
    flow.run()
    flow.provider.completed_at = datetime(2026, 10, 5, tzinfo=timezone.utc)
    flow.model_responses = [ordinary_response(flow.thread_id, status="ADDRESSED", evidence="Exact regression evidence")]
    script = ClosureScript()

    actions = flow.run(closure=script)

    assert flow.model_calls == 1, actions
    assert len(script.calls) == 1 and script.closure_only_calls == []
    assert flow.handoffs == 1
    assert flow_env.cycle.snapshot(flow.pr).accepted_closure is not None


def test_failed_handoff_retention_does_not_admit_validation_or_dispatch(flow_env: Env, monkeypatch: pytest.MonkeyPatch):
    from auto_coder.effective_decision_application import DecisionRetentionError

    flow = make_flow(flow_env, monkeypatch, 7524, "cloud")
    flow.accept_finding()
    configure_gate(flow, monkeypatch)
    with patch("auto_coder.pr_processor.EffectiveDecisionStore.retain", side_effect=DecisionRetentionError("storage unavailable")):
        actions = flow.run(force=True)

    assert flow.model_calls == 0, actions
    assert flow.handoffs == 0 and flow.reviews == []
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    assert flow_env.cycle.snapshot(flow.pr).open_findings


def test_quota_deadline_is_retained_before_validation(flow_env: Env, monkeypatch: pytest.MonkeyPatch):
    from auto_coder.pr_processor import PRActionList

    flow = make_flow(flow_env, monkeypatch, 7525, "cloud")
    flow.accept_finding()
    configure_gate(flow, monkeypatch)
    deferred = PRActionList(["Deferred adversarial correction feedback: quota exhausted"])
    deferred.quota_deferred = True
    deferred.retry_not_before = 4_000_000_000.0
    with patch("auto_coder.pr_processor._send_adversarial_validation_feedback_to_cloud_task", return_value=deferred):
        actions = flow.run(force=True)

    assert flow.model_calls == 0 and flow.handoffs == 0, actions
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    assert flow.status.retry_not_before == 4_000_000_000.0


def test_unpublished_strong_findings_defer_before_review_and_repair(flow_env: Env, monkeypatch: pytest.MonkeyPatch):
    from tests.test_accepted_finding_bridge import accept_strong, finding_json

    flow = make_flow(flow_env, monkeypatch, 7526, "cloud")
    flow.gate_inputs = accept_strong(flow_env, flow.pr, [finding_json("finding-a")])
    configure_gate(flow, monkeypatch)
    with patch("auto_coder.pr_processor._consume_pending_two_tier_publication", return_value=(False, "publication unavailable")) as publication:
        actions = flow.run(force=True)

    assert publication.call_count == 1
    assert flow.model_calls == 0 and flow.handoffs == 0, actions
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    assert flow_env.cycle.snapshot(flow.pr).pending_effect


@pytest.mark.parametrize(
    "case", ["current", "missing", "changed", "wrong_pr", "stale_base", "missing_resolution", "empty_manifest", "scope_unavailable", "stale_head", "recovered", "route_base_sha", "route_base_ref", "route_missing_base", "route_head_ref", "unwitnessed", "pending", "publication_failed"]
)
def test_managed_strong_local_job_manifest(flow_env, monkeypatch, case):
    _exercise_managed_offer(flow_env, monkeypatch, case)


def _exercise_managed_offer(flow_env, monkeypatch, case, *, gap=False):
    import json
    from dataclasses import replace

    from auto_coder.adversarial_validator import managed_requirement_manifest_identity
    from auto_coder.issue_context import managed_review_context
    from auto_coder.local_job_handoff import LocalJobStore
    from auto_coder.pr_correction_job import offer_pr_correction_job
    from auto_coder.pr_processor import ReviewRepairRouteDecision, ReviewRepairRouteDisposition

    flow = make_flow(flow_env, monkeypatch, 7529, "local")
    flow.real_local_allowance = True
    resolution = flow.specifications.revisions[REPO, flow.pr]
    managed = resolution.managed_contract
    assert managed is not None
    contract = replace(CONTRACT, adopted_identity=resolution.adopted_identity, adopted_context=managed_review_context(managed))
    monkeypatch.setattr("tests.test_accepted_finding_bridge.CONTRACT", contract)
    pending = case in ("pending", "publication_failed")
    if pending:
        from auto_coder.github_app_reviewer import ReviewerAppConfig
        from auto_coder.pr_review_effects import ReviewEffectRepository
        from tests.test_accepted_finding_bridge import accept_strong, finding_json
        from tests.test_effective_decision_application import reviewer_for

        flow.gate_inputs = accept_strong(flow_env, flow.pr, [finding_json("finding-a", gap=False)])
        before = flow_env.cycle.snapshot(flow.pr).accepted_strong_round
        assert before.publication_status == "PENDING"
        reviewer = reviewer_for(flow_env.tmp, monkeypatch, flow.router)
        reviewer._api_url = "https://api.github.com"
        monkeypatch.setattr("auto_coder.pr_processor.load_reviewer_app_config", lambda **kw: ReviewerAppConfig("4765828", "client", flow_env.tmp / "reviewer.pem"))
        monkeypatch.setattr("auto_coder.pr_processor.GitHubAppReviewer", lambda config: reviewer)
        if case == "publication_failed":
            flow.router.review_failure = RuntimeError("Publication unavailable")
    else:
        flow.accept_finding(gap=gap)
    inputs = replace(flow.gate_inputs, head_repository=REPO, head_ref="feature-branch", resolution=None if case == "missing_resolution" else resolution)
    monkeypatch.setattr("auto_coder.pr_processor._two_tier_gate_inputs", lambda *_args: inputs)
    live = {**flow.pr_data(), "state": "open"}
    current = managed
    if case == "missing":
        current = None
    elif case == "changed":
        flow.specifications.adopt(REPO, flow.pr, 2401, "## Requirements\nREQ-001: Preserve revised findings.\n")
        current = flow.specifications.revisions[REPO, flow.pr].managed_contract
        assert current is not None and current != managed
    elif case == "wrong_pr":
        live["number"] += 1
    elif case == "stale_base":
        live["base"]["sha"] = "b" * 40
    elif case == "stale_head":
        live["head"]["sha"] = "c" * 40
    elif case == "empty_manifest":
        monkeypatch.setattr("auto_coder.adversarial_validator.managed_requirement_manifest_identity", lambda _resolution: "")
    elif case == "scope_unavailable":
        monkeypatch.setattr("auto_coder.pr_processor.render_bounded_repair_payload", lambda _bundle: "")
    elif case == "unwitnessed":
        live = None

    recovered = case == "recovered" or case.startswith("route_")
    if recovered:

        def recovered_route(disposition, reason, evidence):
            if case == "route_head_ref":
                evidence = replace(evidence, head_ref="other")
            return ReviewRepairRouteDecision(
                ReviewRepairRouteDisposition.RECOVERED_SYNCHRONOUS,
                reason,
                evidence,
                recovered_origin="cloud-publication:11111111-1111-4111-8111-111111111111:fixture",
                backend_name="codex-exec-cloud",
                base_ref={"route_base_ref": "other", "route_missing_base": ""}.get(case, "main"),
                base_sha={"route_base_sha": "d" * 40, "route_missing_base": ""}.get(case, flow.env.base),
            )

        monkeypatch.setattr("tests.test_effective_decision_pr_flow.ReviewRepairRouteDecision", recovered_route)

    # Other PR lifecycle checks resolve the contract independently. Count only
    # the paired role/target resolution used for the outbound job.
    monkeypatch.setattr("auto_coder.managed_implementation_contract.ManagedImplementationContracts.resolve_pr", lambda self, repo, number, **kw: current if (repo, number) == (REPO, flow.pr) else None)
    resolutions = []

    def verified_target(self, repo, number, **kw):
        resolutions.append((repo, number))
        return current, live if current else None

    monkeypatch.setattr("auto_coder.managed_implementation_contract.ManagedImplementationContracts.resolve_pr_with_target", verified_target)
    monkeypatch.setattr("auto_coder.local_review_repair.select_local_review_repair_candidates", lambda _repo: ["codex-exec-cloud"])
    jobs = LocalJobStore(flow_env.tmp / "jobs.sqlite")
    offered = []

    def capture(request, backend):
        job = offer_pr_correction_job(request, backend, store=jobs)
        offered.append(job)
        return job

    monkeypatch.setattr(flow, "_local_offer", capture)
    flow.client.get_pull_request_metadata_strict.reset_mock()
    actions = flow.run()
    if pending:
        flow.client.get_pull_request_metadata_strict.assert_called_once_with(REPO, flow.pr)
        flow.client.get_pull_request_metadata_strict.reset_mock()
    else:
        flow.client.get_pull_request_metadata_strict.assert_not_called()
    assert flow.model_calls == flow.merge.call_count == 0
    assert flow.status.outcome is PRProcessingOutcome.DEFERRED
    if pending:
        snapshot = flow_env.cycle.snapshot(flow.pr)
        receipts = ReviewEffectRepository(REPO).confirmed_strong_publications(flow.pr, before.round_id)
        assert len(flow.reviews) == 1, actions
        if case == "publication_failed":
            assert snapshot.accepted_strong_round == before and snapshot.pending_effect
            assert receipts == () and resolutions == [] and offered == []
            assert any("Strong finding publication is pending" in action for action in actions)
            return
        assert snapshot.accepted_strong_round == replace(before, publication_status="ACKNOWLEDGED")
        assert not snapshot.pending_effect and len(receipts) == 1
    assert resolutions == [(REPO, flow.pr)], actions
    if case not in ("current", "recovered", "pending"):
        assert offered == [], actions
        assert any("Strong finding correction for PR #7529 is deferred: The reviewed Strong" in action for action in actions), actions
        return
    assert len(offered) == 1 and offered[0] is not None, actions
    job = jobs.get(offered[0].job_id)
    assert job is not None and job.backend_name == "codex-exec-cloud"
    assert (job.repository, job.target_number) == (REPO, flow.pr)
    payload = json.loads(job.invocation_input)
    assert (payload["base_ref"], payload["base_sha"]) == (("main", flow.env.base) if recovered else ("", ""))
    assert job.adopted_specification_id == payload["adopted_specification_id"] == managed.adoption.adoption_id
    revision = managed_requirement_manifest_identity(resolution)
    assert revision not in (contract.identity, resolution.adopted_identity, managed.adoption.adoption_id)
    prompt = payload["prompt"]
    assert prompt.count("Requirement Manifest Revision:") == 1
    assert f"Requirement Manifest Revision: `{revision}`" in prompt
    assert f"Reviewed Head SHA: `{flow.head}`" in prompt
    assert managed.render() in prompt and "finding-a" in prompt and flow.retained().blocker_ids[0] in prompt
    flow.run(force=True)
    flow.client.get_pull_request_metadata_strict.assert_not_called()
    assert resolutions == [(REPO, flow.pr)] * 2
    if pending:
        assert len(flow.reviews) == 1
        assert ReviewEffectRepository(REPO).confirmed_strong_publications(flow.pr, before.round_id) == receipts
    assert [item.job_id for item in offered] == [job.job_id, job.job_id]
    assert jobs.get(job.job_id).invocation_input == job.invocation_input
    if case == "recovered":
        assert flow.status.retry_not_before is not None
        assert any("is pending: durable job" in action for action in actions)
    return flow, jobs, job


def test_settled_strong_correction_reentry(flow_env, monkeypatch):
    import json
    from dataclasses import replace

    from auto_coder.effective_decision_application import HANDOFF_WAITING, WAIT_INDETERMINATE
    from auto_coder.execution_trace import get_trace_collector
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobState, LocalJobStore
    from auto_coder.local_review_repair import LocalReviewRepairClaim, LocalReviewRepairStore, admit_local_repair_allowance, local_review_repair_db_path
    from auto_coder.pr_correction_job import PRCorrectionJobAdapter, SettledCorrection, classify_settled_correction

    flow, jobs, job = _exercise_managed_offer(flow_env, monkeypatch, "recovered", gap=True)
    monkeypatch.setattr("auto_coder.local_job_handoff.default_local_job_db_path", lambda: jobs.path)
    request = PRCorrectionJobAdapter._request(job)
    repairs = LocalReviewRepairStore(local_review_repair_db_path(REPO))
    authority, _ = admit_local_repair_allowance(request)
    assert authority is not None
    claim = jobs.claim(job.job_id, "test-runner")
    assert claim and claim.acquired
    workspace = flow.env.tmp / "correction"
    workspace.mkdir()
    assert jobs.bind_workspace(claim, workspace_path=workspace, source_commit=request.head_sha, source_ref=request.head_ref, work_branch=request.head_ref, publication_remote="origin", owner_incarnation=job.upstream_incarnation, owner_generation=job.owner_generation)
    assert jobs.mark_provider_entered(claim)
    owner = LocalReviewRepairClaim(True, "executing", request.attempt_id, repairs.get(request).incarnation)
    assert repairs.mark_invocation_entered(request, owner, local_job_id=job.job_id)
    authority.mark_invocation()
    reason = "Cannot verify a unique matching native turn; check authentication, history bounds and thread activity. Do not resend."
    assert repairs.transition(request, owner, "indeterminate", reason=reason, workspace_path=str(workspace))
    output = json.dumps({"executed": True, "phase": "indeterminate", "published": False, "reason": f"local backend outcome is indeterminate: {reason}"})
    artifact = jobs.persist_result_artifact(claim, InvocationOutcome.FAILED, output)
    assert artifact and jobs.record_result(claim, InvocationOutcome.FAILED, artifact.artifact_id)
    assert jobs.mark_downstream_pending(claim) and jobs.settle(claim, "PR validation wake scheduled")
    settled = jobs.get(job.job_id)
    assert settled.state is LocalJobState.SETTLED
    before = repairs.get(request)
    for changed in (replace(request, base_sha="a" * 40), replace(request, feedback_identities=("other",)), replace(request, adopted_specification_id="other")):
        assert classify_settled_correction(settled, changed, job.backend_name, authority) is SettledCorrection.UNVERIFIED
    for contested in (replace(settled, owner_generation="other"), replace(settled, provider_entered=False), replace(settled, invocation_outcome=InvocationOutcome.COMPLETED)):
        assert classify_settled_correction(contested, request, job.backend_name, authority) is SettledCorrection.UNVERIFIED

    # Read failures and a substituted output cannot retire the ordinary retry.
    for unavailable in (None, replace(artifact, output=output + " ")):
        with patch.object(LocalJobStore, "get_execution_result_artifact", return_value=unavailable):
            retry = flow.run(public_origin=True)
        assert flow.status.outcome is PRProcessingOutcome.DEFERRED and flow.status.retry_not_before is not None, retry
        assert any("requires reconciliation" in action for action in retry)
        assert flow.retained().wait_reason == WAIT_INDETERMINATE

    collector = get_trace_collector()
    collector.clear()
    with collector.start_execution(repository=REPO, item_type="pr", item_number=flow.pr, origin="durable-invalidation-worker"):
        replay = flow.run(public_origin=True)
    events = collector.get_snapshot(repository=REPO, item_type="pr", item_number=flow.pr).events
    assert flow.status.outcome is PRProcessingOutcome.BLOCKED, replay
    assert flow.status.retry_not_before is None and flow.status.error is None
    assert flow.retained().handoff == HANDOFF_WAITING and flow.retained().wait_reason == WAIT_INDETERMINATE
    assert any(job.job_id in action and "Do not resend" in action for action in replay)
    assert not any("is pending" in action for action in replay)
    assert [(event.outcome, event.facts["local_phase"], event.facts["ordinary_reviewer_admitted"]) for event in events if event.stage_id == "pr.repair-delegation"] == [("blocked", "settled_indeterminate", False)]
    assert jobs.get(job.job_id) == settled and jobs.discover_unsettled() == ()
    assert flow.model_calls == flow.merge.call_count == 0
    # Reopening the stores must reach the same decision on explicit evaluation.
    replay = flow.run(public_origin=True, force=True)
    assert flow.status.outcome is PRProcessingOutcome.BLOCKED and flow.status.retry_not_before is None, replay
    assert repairs.get(request) == before
    assert jobs.get_execution_result_artifact(job.job_id, settled.execution_incarnation) == artifact
    assert flow.model_calls == flow.merge.call_count == len(flow.reviews) == 0
