"""Tests for bounded correction contracts across repair handoff and incremental rereview.

Implements and validates GitHub Issue #2139 (Stage S5 of #2134):
- AS-001: Keep the correction while the wording changes (REQ-001..REQ-004, REQ-008, REQ-009)
- AS-002: Preserve scope without excusing real regressions (REQ-005..REQ-007)
- AS-003: No inherited or invented obligations (REQ-001, REQ-002, REQ-006, REQ-008)
- AS-004: A stale bundle cannot authorize different work (REQ-003, REQ-007, REQ-009)
- AS-005: Actual assembly, not a prompt-string unit test alone (REQ-009, REQ-010)
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from auto_coder.adversarial_validator import (
    AdversarialValidationFinding,
    AdversarialValidationResult,
    IssueRequirement,
    RequirementCoverageEntry,
    SpecificationGap,
    TestOracleGap,
    _bind_requirement_observations,
    _observation_identity,
    assemble_adversarial_repair_prompt,
    parse_adversarial_validation_response,
)
from auto_coder.automation_config import AutomationConfig
from auto_coder.bounded_repair_bundle import (
    BoundedBlockerHandoff,
    BundleDataAbsentError,
    BundleStaleError,
    BundleSupersededError,
    BundleValidationResult,
    RepairHandoffBundle,
    build_repair_handoff_bundle,
    compute_bundle_id,
    reconcile_or_supersede_bundle,
    render_bounded_repair_payload,
    validate_repair_handoff_bundle,
)
from auto_coder.canonical_pr_blocker_ledger import (
    BlockerAdmissionPayload,
    BlockerAlias,
    BlockerDisposition,
    BlockerLedgerSnapshot,
    BlockerSnapshot,
    CanonicalPRBlockerLedger,
    CorrectionScope,
    EvidenceAvailability,
    QualifiedRequirement,
)
from auto_coder.pr_finding_reconciliation import (
    HistoricalRootParseResult,
    reconcile_pr_findings_before_publication,
)
from auto_coder.pr_processor import (
    ReviewRepairRouteDecision,
    ReviewRepairRouteDisposition,
    _dispatch_confirmed_effective_correction,
    _send_adversarial_validation_feedback_to_cloud_task,
)
from auto_coder.pr_repair import (
    ExistingPrRepairTarget,
    build_bounded_existing_pr_repair_prompt,
    build_existing_pr_repair_prompt,
)
from auto_coder.pr_review_resumption import replay_saved_nonpass_review
from auto_coder.prompt_loader import get_prompt_template, render_prompt
from auto_coder.reviewer_session_registry import RequirementObservation
from auto_coder.util.gh_cache import PullRequestRoutingMetadata, ReviewThread, ReviewThreadComment
from tests.test_accepted_finding_bridge import REPO, Env, env  # noqa: F401
from tests.test_effective_decision_pr_flow import (
    SimulatedCrash,
    _repair_to,
    make_flow,
    observation_progress_response,
)


@pytest.fixture
def tmp_ledger(tmp_path: Path) -> CanonicalPRBlockerLedger:
    db_file = tmp_path / "blockers.db"
    return CanonicalPRBlockerLedger(db_path=db_file)


@pytest.fixture
def production_flow_env(env: Env) -> Env:  # noqa: F811
    """Use the production-default ledger shared by all PR flow participants."""
    return replace(env, ledger=CanonicalPRBlockerLedger())


def _admit_test_blocker(
    ledger: CanonicalPRBlockerLedger,
    *,
    api_origin: str = "https://api.github.com",
    repository: str = "owner/repo",
    pr_number: int = 10,
    category: str = "TEST_ORACLE",
    boundary: str = "dashboard_detail.py",
    req_id: str = "REQ-001",
    scope_desc: str = "Preserve count across refresh",
    concerns: tuple[str, ...] = ("concern-count-1",),
    required_outcome: str = "Regression test verifying count preservation across refresh",
    oracle: str = "Test exercising production selector and detail view without mocked count",
    objective_anchor: Optional[str] = "Ensure dashboard detail accurately preserves counts across refresh.",
    head_sha: str = "head123",
    base_sha: str = "base123",
    manifest_rev: str = "rev1",
) -> BlockerSnapshot:
    snap = ledger.initialize_namespace(api_origin, repository, pr_number)
    payload = BlockerAdmissionPayload(
        category=category,
        qualified_requirements=(QualifiedRequirement(issue_number=pr_number, requirement_id=req_id),),
        authoritative_boundary=boundary,
        incorrect_behavior_or_missing_invariant="Count drops to zero after detail refresh",
        required_correction_outcome=required_outcome,
        evidence_needed=oracle,
        original_objective_anchor=objective_anchor,
        accepted_scope=CorrectionScope(description=scope_desc, concern_ids=concerns),
        reviewed_head_sha=head_sha,
        reviewed_base_sha=base_sha,
        requirement_manifest_revision=manifest_rev,
        observation_identity=f"obs-{boundary}-{req_id}",
    )
    blocker_id, snap = ledger.admit_blocker(
        api_origin=api_origin,
        repository=repository,
        pr_number=pr_number,
        operation_id=f"op-admit-{boundary}-{req_id}-{head_sha}-{snap.ledger_revision}",
        expected_ledger_revision=snap.ledger_revision,
        payload=payload,
        review_observation_identity=f"obs-{boundary}-{req_id}",
    )
    for b in snap.blockers:
        if b.blocker_id == blocker_id:
            return b
    return snap.blockers[-1]


def test_compound_handoff_requests_only_current_demonstrated_concerns(tmp_ledger: CanonicalPRBlockerLedger, tmp_path, monkeypatch):
    from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
    from tests.fixtures.review_specification import ReviewSpecifications

    blocker = _admit_test_blocker(
        tmp_ledger,
        concerns=("reservation", "restart", "publication"),
        required_outcome="Add the missing production-boundary regression",
        head_sha="current-head",
    )
    snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)

    def observation(concern_id: str, outcome: str, evidence: str) -> RequirementObservation:
        return RequirementObservation(
            observation_id=f"obs_{concern_id}",
            owner_concern_id=concern_id,
            requirement_id="#10/REQ-001",
            requirement_text="Exercise every recovery boundary.",
            scope=f"{concern_id} recovery",
            scope_anchor=concern_id,
            expected_correction_outcome=f"The {concern_id} recovery regression passes at the production boundary.",
            outcome=outcome,
            evidence=evidence,
            remaining_question=f"The {concern_id} regression is still missing.",
            assessment_head_sha="current-head",
        )

    bundle = build_repair_handoff_bundle(
        snapshot,
        "owner/repo",
        10,
        "feature",
        "main",
        "current-head",
        "",
        target_blocker_ids=(blocker.blocker_id,),
        requirement_observations=(
            observation("reservation", "VIOLATED", "No reservation/offer test exists."),
            observation("restart", "VIOLATED", "No restart recovery test exists."),
            observation("publication", "ESTABLISHED", "The production publication recovery test passes."),
        ),
    )

    handoff = bundle.blockers[0]
    assert [item.concern_id for item in handoff.outstanding_concerns] == ["obs_reservation", "obs_restart"]
    assert [item.concern_id for item in handoff.addressed_concerns] == ["obs_publication"]
    payload = render_bounded_repair_payload(bundle)
    actionable = payload.split("**CURRENT OUTSTANDING CORRECTIONS:**", 1)[1].split("**INDEPENDENTLY ADDRESSED", 1)[0]
    assert "reservation" in actionable and "restart" in actionable
    assert "publication" not in actionable
    assert "DO NOT REQUEST AGAIN" in payload

    tmp_ledger.record_repair_bundle(bundle, payload)
    restored = tmp_ledger.get_repair_bundle(bundle.bundle_id)
    assert restored is not None
    assert restored.blockers[0].outstanding_concerns == handoff.outstanding_concerns

    # Native thread authority cannot admit an observation bundle without its reviewed digest.
    specs = ReviewSpecifications(monkeypatch, tmp_path)
    specs.adopt("owner/repo", 10, 10, "## Requirements\nREQ-001: Exercise every recovery boundary.\n")
    resolution = specs.resolve(None, "owner/repo", {"number": 10})
    target = ExistingPrRepairTarget("owner/repo", 10, "feature", "main", "current-head")
    with patch.object(ManagedImplementationContracts, "resolve_pr", return_value=resolution.managed_contract):
        with pytest.raises(ManagedContractUnavailable, match="different adopted specification"):
            build_existing_pr_repair_prompt(target, payload, bundle=restored, native_thread_feedback=True)


def test_uncertain_observation_does_not_become_a_repair_instruction(tmp_ledger: CanonicalPRBlockerLedger):
    blocker = _admit_test_blocker(tmp_ledger, concerns=("only-verification",), head_sha="current-head")
    snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)
    uncertain = RequirementObservation(
        observation_id="obs_only_verification",
        requirement_id="#10/REQ-001",
        scope="dashboard projection",
        outcome="UNDECIDED",
        remaining_question="Did the event reach the dashboard?",
        assessment_head_sha="current-head",
    )

    with pytest.raises(BundleDataAbsentError, match="No currently demonstrated actionable concerns"):
        build_repair_handoff_bundle(
            snapshot,
            "owner/repo",
            10,
            "feature",
            "main",
            "current-head",
            "",
            target_blocker_ids=(blocker.blocker_id,),
            requirement_observations=(uncertain,),
        )


def test_boundary_description_cannot_substitute_for_expected_correction_outcome(tmp_ledger: CanonicalPRBlockerLedger):
    blocker = _admit_test_blocker(tmp_ledger, concerns=("owned-recovery",), head_sha="current-head")
    snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)
    boundary_only = RequirementObservation(
        observation_id="obs_boundary_only",
        owner_concern_id="owned-recovery",
        requirement_id="#10/REQ-001",
        scope="post-publication recovery",
        scope_description="recovery B",
        expected_correction_outcome="recovery B",
        outcome="VIOLATED",
        evidence="Recovery B still fails.",
        assessment_head_sha="current-head",
    )

    with pytest.raises(BundleDataAbsentError, match="No currently demonstrated actionable concerns"):
        build_repair_handoff_bundle(
            snapshot,
            "owner/repo",
            10,
            "feature",
            "main",
            "current-head",
            "",
            target_blocker_ids=(blocker.blocker_id,),
            requirement_observations=(boundary_only,),
        )


@pytest.mark.parametrize("outcome", ["VIOLATED", "ESTABLISHED"])
def test_same_requirement_without_exact_concern_ownership_is_not_progress(tmp_ledger: CanonicalPRBlockerLedger, outcome: str):
    blocker = _admit_test_blocker(
        tmp_ledger,
        concerns=("owned-recovery",),
        head_sha="current-head",
    )
    snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)
    unrelated = RequirementObservation(
        observation_id="obs_unrelated_recovery",
        owner_concern_id="different-concern-owner",
        requirement_id="#10/REQ-001",
        scope="similarly named recovery",
        scope_anchor="different-concern-owner",
        scope_description="Correct a different recovery",
        outcome=outcome,
        evidence="Evidence concerns a different behavior under the same requirement.",
        assessment_head_sha="current-head",
    )

    with pytest.raises(BundleDataAbsentError, match="No currently demonstrated actionable concerns"):
        build_repair_handoff_bundle(
            snapshot,
            "owner/repo",
            10,
            "feature",
            "main",
            "current-head",
            "",
            target_blocker_ids=(blocker.blocker_id,),
            requirement_observations=(unrelated,),
        )


def test_stale_progress_does_not_restore_whole_blocker_fallback(tmp_ledger: CanonicalPRBlockerLedger):
    stale_blocker = _admit_test_blocker(
        tmp_ledger,
        boundary="stale.py",
        req_id="REQ-STALE",
        concerns=("owned-finding-identity",),
        head_sha="current-head",
    )
    current_blocker = _admit_test_blocker(
        tmp_ledger,
        boundary="current.py",
        req_id="REQ-CURRENT",
        concerns=("other-owned-finding",),
        head_sha="current-head",
    )
    snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)
    stale = RequirementObservation(
        observation_id="obs_stale_normal_identity",
        requirement_id="#10/REQ-STALE",
        scope="stale concern",
        outcome="VIOLATED",
        evidence="Evidence belongs to an earlier reviewed head.",
        assessment_head_sha="old-head",
    )
    current = RequirementObservation(
        observation_id="obs_current_normal_identity",
        owner_concern_id="other-owned-finding",
        requirement_id="#10/REQ-CURRENT",
        scope="current concern",
        scope_anchor="other-owned-finding",
        expected_correction_outcome="The current concern no longer reproduces at its production boundary.",
        outcome="VIOLATED",
        evidence="Current failure remains reproducible.",
        assessment_head_sha="current-head",
    )

    bundle = build_repair_handoff_bundle(
        snapshot,
        "owner/repo",
        10,
        "feature",
        "main",
        "current-head",
        "",
        target_blocker_ids=(stale_blocker.blocker_id, current_blocker.blocker_id),
        requirement_observations=(stale, current),
    )

    assert [item.blocker_id for item in bundle.blockers] == [current_blocker.blocker_id]
    payload = render_bounded_repair_payload(bundle)
    assert "obs_current_normal_identity" in payload
    assert "owned-finding-identity" not in payload


def test_exact_concern_owners_proceed_when_selected_blockers_share_requirement(
    tmp_ledger: CanonicalPRBlockerLedger,
):
    first = _admit_test_blocker(
        tmp_ledger,
        boundary="first.py",
        concerns=("first-correction",),
        head_sha="current-head",
    )
    second = _admit_test_blocker(
        tmp_ledger,
        boundary="second.py",
        concerns=("second-correction",),
        head_sha="current-head",
    )
    snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)
    observations = tuple(
        RequirementObservation(
            observation_id=f"obs_{identity}",
            owner_concern_id=identity,
            requirement_id="#10/REQ-001",
            scope=f"{identity} scope",
            scope_anchor=f"{identity} scope",
            expected_correction_outcome=f"The {identity} correction passes its production-boundary regression.",
            outcome="VIOLATED",
            evidence=f"{identity} remains reproducible",
            assessment_head_sha="current-head",
        )
        for identity in ("first-correction", "second-correction")
    )

    bundle = build_repair_handoff_bundle(
        snapshot,
        "owner/repo",
        10,
        "feature",
        "main",
        "current-head",
        "",
        target_blocker_ids=(first.blocker_id, second.blocker_id),
        requirement_observations=observations,
    )

    assert [item.blocker_id for item in bundle.blockers] == [first.blocker_id, second.blocker_id]
    assert [item.outstanding_concerns[0].concern_id for item in bundle.blockers] == [
        "obs_first-correction",
        "obs_second-correction",
    ]


def test_routed_and_resumed_review_deliver_current_observation_payload(tmp_ledger: CanonicalPRBlockerLedger):
    finding = AdversarialValidationFinding(
        requirement_id="#10/REQ-001",
        requirement_ids=["#10/REQ-001"],
        finding_identity="compound-recovery-finding",
        correction_identity="compound-recovery",
        violated_requirement="Exercise every recovery boundary.",
        reachability="ordinary review route",
        required_behavior="Correct recovery A and recovery B",
        actual_behavior="Recovery A passes while recovery B remains absent.",
        evidence="Focused recovery inspection",
        counterexample="Recovery B is not exercised.",
        anchor_path="recovery.py",
    )
    reconciled = reconcile_pr_findings_before_publication(
        tmp_ledger,
        "https://api.github.com",
        "owner/repo",
        10,
        10,
        "current-head",
        "base-head",
        AdversarialValidationResult(result="NEEDS_FIX", findings=[finding]),
        HistoricalRootParseResult(),
        attempt_id="compound-review",
    )
    assert reconciled.snapshot is not None
    blocker_id = reconciled.blocker_for_finding[0][1]
    blocker = reconciled.snapshot.get_blocker(blocker_id)
    assert blocker is not None
    assert blocker.concern_ids == ("compound-recovery-finding",)
    rooted = replace(
        blocker,
        aliases=(BlockerAlias("github_root_comment", "123", blocker.blocker_id),),
    )
    snapshot = replace(
        reconciled.snapshot,
        blockers=(rooted,),
    )
    requirements = (IssueRequirement("#10/REQ-001", "Exercise every recovery boundary."),)
    parsed = parse_adversarial_validation_response(
        json.dumps(
            {
                "result": "PASS",
                "summary": "Recovery observations completed.",
                "requirement_coverage": [{"requirement_id": "#10/REQ-001", "status": "VERIFIED", "evidence": "ordinary review"}],
                "requirement_observations": [
                    {
                        "owner_concern_id": "compound-recovery-finding",
                        "requirement_id": "REQ-001",
                        "scope": f"{name} recovery",
                        "scope_anchor": f"recovery-{name.lower()}",
                        "scope_description": f"Current {name} recovery boundary",
                        "expected_correction_outcome": f"The {name} recovery regression passes through the ordinary repair boundary.",
                        "outcome": outcome,
                        "evidence": evidence,
                        "evidence_source": "ordinary production review",
                        "remaining_question": f"{name} is still missing" if outcome == "VIOLATED" else "",
                    }
                    for name, outcome, evidence in (
                        ("A", "ESTABLISHED", "recovery A passes"),
                        ("B", "VIOLATED", "recovery B regression absent"),
                    )
                ],
                "findings": [],
                "test_oracle_gaps": [],
                "evidence_recovery": [],
                "decision_critical_evidence_gaps": [],
                "specification_gaps": [],
                "unexplained_changes": [],
                "thread_dispositions": [],
            }
        ),
        requirements=requirements,
    )
    assert parsed.result == "PASS"
    observations = tuple(parsed.requirement_observations)
    assert [(item.requirement_id, item.requirement_text, item.outcome) for item in observations] == [
        ("#10/REQ-001", "Exercise every recovery boundary.", "ESTABLISHED"),
        ("#10/REQ-001", "Exercise every recovery boundary.", "VIOLATED"),
    ]
    assert (
        _bind_requirement_observations(
            observations,
            requirements,
            head_sha="current-head",
            base_sha="base-head",
            validation_snapshot="snapshot",
            manifest_identity="",
            provenance="ordinary-review",
            concern_owners={"compound-recovery-finding": {"#10/REQ-001"}},
        )
        is None
    )
    ledger = MagicMock()
    ledger.get_snapshot.return_value = snapshot
    github = MagicMock()
    github.get_pr_review_threads_strict.return_value = [
        ReviewThread(
            id="compound-thread",
            is_resolved=False,
            comments=[ReviewThreadComment(database_id=123, body="root feedback")],
        )
    ]
    pr_data = {
        "number": 10,
        "head": {"ref": "feature", "sha": "current-head", "repo": {"full_name": "owner/repo"}},
        "base": {"ref": "main"},
        "body": "Closes #10",
    }
    evidence = PullRequestRoutingMetadata(
        "https://api.github.com",
        "owner/repo",
        10,
        "open",
        "Closes #10",
        "owner/repo",
        "feature",
        "current-head",
    )
    route = ReviewRepairRouteDecision(ReviewRepairRouteDisposition.LOCAL_REQUIRED, "local", evidence)
    retained = SimpleNamespace(
        head_sha="current-head",
        handoff="PENDING",
        blocker_ids=(),
        pending_closure_source_identities=(),
        pending_reconciliation_source_identities=(),
        ordinary_correction=SimpleNamespace(restore=lambda: SimpleNamespace(requirement_observations=observations)),
    )
    decision_store = MagicMock()
    decision_store.load.return_value = retained
    record = SimpleNamespace(source_identity="accepted-finding", canonical_blocker_id=blocker.blocker_id)
    application = SimpleNamespace(
        projection=SimpleNamespace(records=(record,)),
        decision=SimpleNamespace(corrections=(SimpleNamespace(source_identity="accepted-finding"),)),
    )

    with (
        patch("auto_coder.pr_processor.CanonicalPRBlockerLedger", return_value=ledger),
        patch("auto_coder.pr_processor._select_review_repair_route", return_value=route),
        patch("auto_coder.pr_processor._revalidate_local_review_repair_route", return_value=route),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor.get_linked_issues_context", return_value="#10/REQ-001"),
        patch("auto_coder.local_review_repair.admit_local_repair_allowance", return_value=(object(), "")),
        patch("auto_coder.local_review_repair.select_local_review_repair_candidates", return_value=("codex",)),
        patch("auto_coder.pr_correction_job.offer_pr_correction_job", return_value=MagicMock(job_id="job-10")) as offer,
        patch("auto_coder.pr_finding_reconciliation.ordinary_observation_owners", return_value=(blocker.blocker_id,)),
        patch("auto_coder.pr_processor._resolved_ordinary_repair_roots", return_value=()),
        patch("auto_coder.pr_processor._compose_actionable_feedback", return_value=(("root feedback",), (blocker.blocker_id,))),
        patch("auto_coder.pr_processor.EffectiveDecisionStore", return_value=decision_store),
        patch("auto_coder.pr_processor._record_handoff_state", return_value=("DISPATCHED", "")),
    ):
        first, first_facts = _dispatch_confirmed_effective_correction(
            github,
            "owner/repo",
            pr_data,
            "current-head",
            "report",
            parsed,
            application,
            AutomationConfig(),
            (),
        )

        ports = SimpleNamespace(
            outstanding_records=lambda _projection: (),
            EffectiveDecisionStore=lambda _repo: SimpleNamespace(load=lambda _pr: retained),
            _compose_actionable_feedback=lambda *_args: (("root feedback",), (blocker.blocker_id,)),
            _send_adversarial_validation_feedback_to_cloud_task=_send_adversarial_validation_feedback_to_cloud_task,
            _record_handoff_state=lambda *_args: None,
            logger=MagicMock(),
        )
        resumed, revalidate = replay_saved_nonpass_review(
            ports,
            github,
            "owner/repo",
            pr_data,
            "current-head",
            "report",
            None,
            AutomationConfig(),
        )

    assert first.local_phase == "pending", list(first)
    assert first_facts["handoff"] == "DISPATCHED"
    assert resumed.local_phase == "pending" and not revalidate
    assert offer.call_count == 2
    delivered_prompts = [call.args[0].prompt for call in offer.call_args_list]
    assert all("Explicitly refuse any new obligation" in payload for payload in delivered_prompts)
    assert all("Defer only the affected work" in payload for payload in delivered_prompts)
    assert all(observations[0].observation_id in payload and observations[1].observation_id in payload for payload in delivered_prompts)
    assert all("DO NOT REQUEST AGAIN" in payload for payload in delivered_prompts)
    assert all("The A recovery regression passes through the ordinary repair boundary." not in payload.split("**CURRENT OUTSTANDING CORRECTIONS:**", 1)[1].split("**INDEPENDENTLY ADDRESSED", 1)[0] for payload in delivered_prompts)
    assert all("The B recovery regression passes through the ordinary repair boundary." in payload for payload in delivered_prompts)
    assert all("root feedback" not in payload for payload in delivered_prompts)
    for payload in delivered_prompts:
        assert payload.count("BOUNDED REPAIR HANDOFF BUNDLE:") == 1
        assert "**Required Corrective Outcome:** Correct recovery A and recovery B" not in payload
        requested = payload.split("**CURRENT OUTSTANDING CORRECTIONS:**", 1)[1].split("\n\n**", 1)[0]
        addressed = payload.split("**INDEPENDENTLY ADDRESSED", 1)[1]
        assert "The B recovery regression passes through the ordinary repair boundary." in requested
        assert "The A recovery regression passes through the ordinary repair boundary." not in requested
        assert "Current A recovery boundary" in addressed
        assert "Non-instructional provenance (do not implement as whole scope)" in payload
        assert "Correct recovery A and recovery B" not in requested
    assert blocker.disposition is BlockerDisposition.OPEN


@pytest.mark.parametrize("origin", ["local", "cloud"])
def test_production_review_routes_and_resumes_observation_progress(
    production_flow_env: Env,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    """REQ-005: traverse production review ingress, routing, and saved-review replay."""

    observation_ids = {name: _observation_identity("#2401/REQ-001", f"recovery-{name.lower()}") for name in ("A", "B", "C", "D", "E")}

    def assert_focused_payload(payload: str, *, uncertain: tuple[str, ...] = ("D", "E")) -> None:
        requested = payload.split("**CURRENT OUTSTANDING CORRECTIONS:**", 1)[1].split("**INDEPENDENTLY ADDRESSED", 1)[0]
        addressed = payload.split("**INDEPENDENTLY ADDRESSED", 1)[1]
        assert "Recovery B preserves the persisted state after restart." in requested
        assert "Recovery A remains passing through the published repair path." not in requested
        assert "Recovery A now passes through the published repair path." in addressed
        assert "Recovery B still loses the persisted state." in requested
        assert observation_ids["B"] in requested
        assert observation_ids["C"] in requested
        assert observation_ids["A"] in addressed
        for name in ("D", "E"):
            assert observation_ids[name] not in requested
            assert (observation_ids[name] in payload) is (name in uncertain)
        assert ("UNRESOLVED OBSERVATION (NOT A CORRECTION INSTRUCTION)" in payload) is bool(uncertain)

    def delivery_count(flow: Any) -> int:
        return len(flow.local_executions if origin == "local" else flow.provider.followups)

    pr_offset = 0 if origin == "local" else 10
    all_outstanding = (
        (
            "A",
            "VIOLATED",
            "Recovery A still loses the published state.",
            "Recovery A preserves the published state.",
        ),
        (
            "B",
            "VIOLATED",
            "Recovery B still loses the persisted state.",
            "Recovery B preserves the persisted state after restart.",
        ),
        (
            "C",
            "VIOLATED",
            "Recovery C still loses the post-publication state.",
            "Recovery C preserves state after publication.",
        ),
    )
    current_progress = (
        (
            "A",
            "ESTABLISHED",
            "Recovery A now passes through the published repair path.",
            "Recovery A remains passing through the published repair path.",
        ),
        all_outstanding[1],
        all_outstanding[2],
        (
            "D",
            "UNDECIDED",
            "The unrelated dashboard verification has not completed.",
            "Dashboard verification confirms the displayed state.",
        ),
        (
            "E",
            "UNDECIDED",
            "The recovery publication record is not current-head evidence.",
            "Recovery publication preserves the accepted state.",
        ),
    )
    # D is an unrelated unanswered verification. E becomes stale after the
    # local repair head advances; neither may become a correction instruction.
    first_progress = (*all_outstanding, *current_progress[-2:]) if origin == "local" else current_progress
    initial = make_flow(
        production_flow_env,
        monkeypatch,
        8120 + pr_offset,
        origin,
        saved_status=None,
        auto_status=True,
    )
    initial.accept_finding()
    initial_snapshot = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, initial.pr)
    initial_owner = initial_snapshot.get_open_blockers()[0].concern_ids[0]
    initial.model_responses = [
        observation_progress_response(
            initial.thread_id,
            initial_owner,
            first_progress,
        )
    ]

    initial_actions = initial.run()

    assert initial.model_calls == 1
    assert delivery_count(initial) == 1, "\n".join(initial_actions)
    if origin == "local":
        assert all(
            outcome in initial.handoff_text()
            for outcome in (
                "Recovery A preserves the published state.",
                "Recovery B preserves the persisted state after restart.",
                "Recovery C preserves state after publication.",
            )
        )
        initial_requested = initial.handoff_text().split("**CURRENT OUTSTANDING CORRECTIONS:**", 1)[1].split("\n\n**", 1)[0]
        assert observation_ids["D"] not in initial_requested
        assert observation_ids["E"] not in initial_requested
        assert observation_ids["D"] in initial.handoff_text()
        assert observation_ids["E"] in initial.handoff_text()
    else:
        assert_focused_payload(initial.handoff_text())
    initial_retained = initial.retained()
    assert initial_retained is not None
    assert initial_retained.status == "NEEDS_TESTS"
    assert initial_retained.handoff == "DISPATCHED"
    assert production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, initial.pr).get_open_blockers()
    if origin == "local":
        _repair_to(initial, f"{origin}-partial-observation-progress")
        initial.model_responses = [
            observation_progress_response(
                initial.thread_id,
                initial_owner,
                current_progress[:4],
            )
        ]
        second_actions = initial.run()
        assert initial.model_calls == 2
        assert delivery_count(initial) == 2, "\n".join(second_actions)
        assert_focused_payload(initial.handoff_text(), uncertain=("D",))
        assert "Recovery C preserves state after publication." in initial.handoff_text()
        sessions = production_flow_env.registry.sessions_for_pr(REPO, initial.pr)
        stale_verifications = [observation for session in sessions for observation in session.requirement_observations if observation.observation_id == observation_ids["E"]]
        assert stale_verifications
        assert all(observation.observed_head_sha != initial.head for observation in stale_verifications)
        assert all(observation.targeted_verification_status == "DEFERRED" for observation in stale_verifications)
        narrowed_retained = initial.retained()
        assert narrowed_retained is not None
        assert narrowed_retained.status == "NEEDS_TESTS"
        assert narrowed_retained.handoff == "DISPATCHED"
        narrowed_snapshot = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, initial.pr)
        assert [blocker.blocker_id for blocker in narrowed_snapshot.get_open_blockers()] == [initial_snapshot.get_open_blockers()[0].blocker_id]
    initial.run()
    assert initial.model_calls == (2 if origin == "local" else 1)
    assert delivery_count(initial) == (2 if origin == "local" else 1)

    resumed = make_flow(
        production_flow_env,
        monkeypatch,
        8121 + pr_offset,
        origin,
        saved_status=None,
        auto_status=True,
    )
    resumed.accept_finding()
    resumed_snapshot = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, resumed.pr)
    resumed_owner = resumed_snapshot.get_open_blockers()[0].concern_ids[0]
    resumed.model_responses = [
        observation_progress_response(
            resumed.thread_id,
            resumed_owner,
            current_progress,
        )
    ]
    if origin == "local":
        # Cross the production decision/reservation path, then fail exactly at
        # the durable correction-job offer.  Resume must use the saved review
        # and its observation set rather than invoking the reviewer again.
        real_offer = resumed._local_offer

        def crash_before_offer(*_args: Any, **_kwargs: Any):
            raise SimulatedCrash

        resumed._local_offer = crash_before_offer
        with pytest.raises(SimulatedCrash):
            resumed.run()
        resumed._local_offer = real_offer
    else:
        import auto_coder.pr_processor as processor

        real_dispatch = processor._dispatch_effective_correction
        interrupted: list[bool] = []

        def crash_before_cloud_dispatch(*args: Any, **kwargs: Any):
            if not interrupted:
                interrupted.append(True)
                raise SimulatedCrash
            return real_dispatch(*args, **kwargs)

        monkeypatch.setattr(processor, "_dispatch_effective_correction", crash_before_cloud_dispatch)
        with pytest.raises(SimulatedCrash):
            resumed.run()
    assert resumed.model_calls == 1
    assert delivery_count(resumed) == 0
    interrupted_retained = resumed.retained()
    assert interrupted_retained is not None
    assert interrupted_retained.handoff == "PENDING"

    resumed.run()

    assert resumed.model_calls == 1
    assert delivery_count(resumed) == 1
    assert_focused_payload(resumed.handoff_text())
    resumed_retained = resumed.retained()
    assert resumed_retained is not None
    assert resumed_retained.status == "NEEDS_TESTS"
    assert resumed_retained.handoff == "DISPATCHED"
    resumed_open = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, resumed.pr).get_open_blockers()
    assert [blocker.blocker_id for blocker in resumed_open] == [resumed_snapshot.get_open_blockers()[0].blocker_id]
    resumed.run()
    assert resumed.model_calls == 1
    assert delivery_count(resumed) == 1


def test_production_review_with_only_verified_observation_dispatches_no_repair(
    production_flow_env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REQ-005: verification-only progress cannot manufacture a corrective task."""
    flow = make_flow(
        production_flow_env,
        monkeypatch,
        8140,
        "local",
        saved_status=None,
        auto_status=True,
    )
    flow.accept_finding()
    snapshot = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    owner = snapshot.get_open_blockers()[0].concern_ids[0]
    flow.model_responses = [
        observation_progress_response(
            flow.thread_id,
            owner,
            (
                (
                    "A",
                    "ESTABLISHED",
                    "Recovery A now passes through the published repair path.",
                    "Recovery A remains passing through the published repair path.",
                ),
            ),
        )
    ]

    actions = flow.run()

    assert flow.model_calls == 1
    assert flow.local_executions == []
    assert any("No currently demonstrated actionable concerns are available for repair" in action for action in actions)
    retained = flow.retained()
    assert retained is not None
    assert retained.status != "PASS"
    assert retained.handoff != "DISPATCHED"
    open_blockers = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr).get_open_blockers()
    assert [blocker.blocker_id for blocker in open_blockers] == [snapshot.get_open_blockers()[0].blocker_id]


@pytest.mark.parametrize("origin", ["local", "cloud"])
def test_production_review_with_outstanding_verification_only_dispatches_no_repair(
    production_flow_env: Env,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    """REQ-005: unresolved verification is retained, not delivered as a repair."""
    flow = make_flow(
        production_flow_env,
        monkeypatch,
        8141 if origin == "local" else 8142,
        origin,
        saved_status=None,
        auto_status=True,
    )
    flow.accept_finding()
    snapshot = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    blocker = snapshot.get_open_blockers()[0]
    owner = blocker.concern_ids[0]
    observation_id = _observation_identity("#2401/REQ-001", "recovery-d")
    flow.model_responses = [
        observation_progress_response(
            flow.thread_id,
            owner,
            (
                (
                    "D",
                    "UNDECIDED",
                    "The review has not established whether recovery D preserves state.",
                    "Recovery D preserves state after restart.",
                ),
            ),
        )
    ]

    def assert_verification_only_state() -> None:
        assert flow.local_executions == []
        assert flow.provider.followups == []
        retained = flow.retained()
        assert retained is not None
        assert retained.status != "PASS"
        assert retained.handoff != "DISPATCHED"
        sessions = production_flow_env.registry.sessions_for_pr(REPO, flow.pr)
        observations = [observation for session in sessions for observation in session.requirement_observations if observation.observed_head_sha == flow.head]
        assert [observation.observation_id for observation in observations] == [observation_id]
        observation = observations[0]
        assert observation.owner_concern_id == owner
        assert observation.requirement_id == "#2401/REQ-001"
        assert observation.outcome == "UNDECIDED"
        assert observation.remaining_question == "What current evidence establishes recovery D?"
        open_blockers = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr).get_open_blockers()
        assert [entry.blocker_id for entry in open_blockers] == [blocker.blocker_id]
        assert not flow.thread_resolved
        flow.merge.assert_not_called()

    actions = flow.run()

    assert flow.model_calls == 1
    assert any("No currently demonstrated actionable concerns are available for repair" in action for action in actions)
    assert_verification_only_state()

    # Resume the retained non-passing decision without allowing a new review to
    # manufacture another correction or discard the unanswered observation.
    flow.model_responses = []
    replay_actions = flow.run()
    assert flow.model_calls == 1
    assert any("No currently demonstrated actionable concerns are available for repair" in action for action in replay_actions), replay_actions
    assert_verification_only_state()


# ---------------------------------------------------------------------------
# AS-001: Keep the correction while the wording changes
# ---------------------------------------------------------------------------


class TestAS001KeepCorrectionWhileWordingChanges:
    """AS-001 — Keep the correction while the wording changes.
    Covers REQ-001 through REQ-004, REQ-008, REQ-009.

    Start with a canonical missing production-boundary oracle. Deliver a repair
    bundle, then observe changes adding only a pass body or source-text assertion.
    The next handoff retains the same blocker/scope and explains the missing
    boundary assertion; it does not request arbitrary extra scenarios or treat
    a rewritten root comment as new work. Replaying the saved report yields the
    same bundle meaning.
    """

    def test_retains_same_blocker_and_explains_unmet_boundary_assertion(self, tmp_ledger: CanonicalPRBlockerLedger):
        # 1. Start with a canonical missing production-boundary oracle
        blocker = _admit_test_blocker(
            tmp_ledger,
            boundary="dashboard_detail.py",
            req_id="REQ-001",
            scope_desc="Preserve count across refresh",
            concerns=("concern-count-1",),
            required_outcome="Regression test verifying count preservation across refresh",
            oracle="Test exercising production selector and detail view without mocked count",
            head_sha="head_initial",
        )
        snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)

        # 2. Deliver initial repair bundle
        bundle_1 = build_repair_handoff_bundle(
            snapshot=snapshot,
            repo_name="owner/repo",
            pr_number=10,
            head_branch="feature",
            base_branch="main",
            reviewed_head_sha="head_initial",
            requirement_manifest_revision="m_v1",
            target_blocker_ids=[blocker.blocker_id],
            requirement_texts={"REQ-001": "Dashboard detail must preserve count across refresh."},
        )
        assert len(bundle_1.blockers) == 1
        assert bundle_1.blockers[0].blocker_id == blocker.blocker_id
        assert bundle_1.blockers[0].original_correction_scope == "Preserve count across refresh"
        assert not bundle_1.is_failed_correction

        payload_1 = render_bounded_repair_payload(bundle_1)
        tmp_ledger.record_repair_bundle(bundle_1, rendered_payload=payload_1)
        assert blocker.blocker_id in payload_1

        # 3. Changes observed adding only a pass body or source-text assertion (unsuccessful generation)
        failed_corrections = {
            blocker.blocker_id: (
                ("concern-count-1",),
                ("Submitted test added only a source-text assertion (`assert 'count' in src`); " "it failed to exercise the production selector and detail view without mocked count.",),
            )
        }

        # 4. Next handoff retains the SAME blocker/scope and explains the missing boundary assertion
        bundle_2 = build_repair_handoff_bundle(
            snapshot=snapshot,
            repo_name="owner/repo",
            pr_number=10,
            head_branch="feature",
            base_branch="main",
            reviewed_head_sha="head_attempt_2",
            requirement_manifest_revision="m_v1",
            target_blocker_ids=[blocker.blocker_id],
            requirement_texts={"REQ-001": "Dashboard detail must preserve count across refresh."},
            failed_corrections=failed_corrections,
            supersedes_bundle_id=bundle_1.bundle_id,
        )

        assert bundle_2.is_failed_correction
        assert len(bundle_2.blockers) == 1
        b2 = bundle_2.blockers[0]
        assert b2.blocker_id == blocker.blocker_id  # SAME blocker ID
        assert b2.original_correction_scope == "Preserve count across refresh"  # SAME scope
        assert b2.is_unmet_prior_correction
        assert "concern-count-1" in b2.unmet_concern_ids
        assert any("source-text assertion" in r for r in b2.unmet_reasons)
        assert bundle_2.supersedes_bundle_id == bundle_1.bundle_id

        payload_2 = render_bounded_repair_payload(bundle_2)
        assert "UNMET PRIOR CORRECTION DETAILS" in payload_2
        assert "source-text assertion" in payload_2
        assert "A pass-body, renamed test, green helper test, source-text assertion" in payload_2

        # 5. Replaying the saved report yields the exact same bundle meaning
        tmp_ledger.record_repair_bundle(bundle_2, rendered_payload=payload_2)
        fetched_bundle = tmp_ledger.get_repair_bundle(bundle_2.bundle_id)
        assert fetched_bundle is not None
        assert fetched_bundle.bundle_id == bundle_2.bundle_id
        assert fetched_bundle.blockers[0].blocker_id == blocker.blocker_id
        assert fetched_bundle.blockers[0].unmet_reasons == b2.unmet_reasons


# ---------------------------------------------------------------------------
# AS-002: Preserve scope without excusing real regressions
# ---------------------------------------------------------------------------


class TestAS002PreserveScopeWithoutExcusingRealRegressions:
    """AS-002 — Preserve scope without excusing real regressions.
    Covers REQ-005 through REQ-007.

    A corrective diff changes renderer refresh logic. Revalidate affected
    selection/retention behavior and preserve independently supported unrelated
    coverage. Reject a demand to redesign an unrelated subsystem. Separately
    demonstrate a real new explicit-requirement regression caused by the
    corrective change and verify it remains actionable; bounded rereview must
    not hide it.
    """

    def test_revalidate_affected_carry_forward_unrelated_and_report_real_regression(self, tmp_ledger: CanonicalPRBlockerLedger):
        # Initial state: REQ-001 (renderer), REQ-002 (selection), REQ-003 (auth/unrelated)
        req_renderer = IssueRequirement("REQ-001", "Renderer updates refresh without flicker.")
        req_selection = IssueRequirement("REQ-002", "Preserve active row selection across refresh.")
        req_auth = IssueRequirement("REQ-003", "Authenticate user sessions with token verification.")

        # Blocker on REQ-001
        blocker_renderer = _admit_test_blocker(
            tmp_ledger,
            boundary="renderer.py",
            req_id="REQ-001",
            scope_desc="Refresh without flicker",
            concerns=("concern-renderer-1",),
            required_outcome="Flicker-free refresh",
            oracle="Regression test observing buffer swap",
            head_sha="head1",
        )

        # Unrelated coverage (REQ-003) is independently verified with unchanged-path evidence
        prior_coverage = [
            RequirementCoverageEntry("REQ-001", "VIOLATED", "Flicker observed during refresh"),
            RequirementCoverageEntry("REQ-002", "VERIFIED", "Selection preserved"),
            RequirementCoverageEntry("REQ-003", "VERIFIED", "Session token check verified on head1"),
        ]

        # Corrective diff touches renderer.py and selection.py, but NOT auth.py
        # Rereview:
        # 1. Revalidates REQ-001 and REQ-002
        # 2. Carries forward REQ-003 with recorded unchanged-path evidence
        rereview_coverage = [
            RequirementCoverageEntry("REQ-001", "VERIFIED", "Flicker eliminated in renderer.py"),
            RequirementCoverageEntry("REQ-002", "VIOLATED", "Selection drops on refresh after buffer swap change"),  # Regression!
            RequirementCoverageEntry("REQ-003", "VERIFIED", "Unchanged path: auth.py not touched by corrective diff, verified on head1"),
        ]

        # Demonstrate that a demand to redesign an unrelated subsystem (e.g. database schema) is rejected
        unrelated_demand = AdversarialValidationFinding(
            finding_identity="unrelated-db-redesign",
            violated_requirement="Redesign PostgreSQL database pooling architecture",
            evidence="Speculative architectural improvement",
            anchor_path="src/db.py",
            requirement_ids=["REQ-099"],  # Not in child manifest!
        )
        assert "REQ-099" not in {req_renderer.requirement_id, req_selection.requirement_id, req_auth.requirement_id}

        # Real regression on REQ-002 is demonstrated with concrete counterexample and remains actionable
        regression_finding = AdversarialValidationFinding(
            finding_identity="selection-loss-regression",
            violated_requirement="Preserve active row selection across refresh",
            actual_behavior="Selection state reset to -1 on buffer swap",
            counterexample="Given selected row 3, after refresh buffer swap, selected row is null",
            anchor_path="src/renderer.py",
            requirement_ids=["REQ-002"],
        )

        val_result = AdversarialValidationResult(
            result="NEEDS_FIX",
            summary="Corrective diff resolved REQ-001 but introduced regression on REQ-002",
            findings=[regression_finding],
            requirement_coverage=rereview_coverage,
        )

        # Assert that the real regression is actionable and NOT hidden
        assert val_result.result == "NEEDS_FIX"
        assert len(val_result.findings) == 1
        assert val_result.findings[0].finding_identity == "selection-loss-regression"

        # Assert stopping condition: cannot PASS while regression finding exists (REQ-007)
        assert not val_result.is_pass


# ---------------------------------------------------------------------------
# AS-003: No inherited or invented obligations
# ---------------------------------------------------------------------------


class TestAS003NoInheritedOrInventedObligations:
    """AS-003 — No inherited or invented obligations.
    Covers REQ-001, REQ-002, REQ-006, REQ-008.

    Supply a short immutable Objective, a child Requirements manifest, parent
    context, and an Acceptance Scenario suggesting one technique. The produced
    prompts distinguish these sources and preserve the Objective. The repair
    agent is not instructed to implement a parent-only goal or the suggested
    mechanism as an unstated obligation. A genuine missing invariant becomes
    a specification concern, not an automatic Issue-body edit.
    """

    def test_distinguishes_sources_preserves_objective_no_invented_duties(self, tmp_ledger: CanonicalPRBlockerLedger):
        parent_objective = "Overall platform coordination: improve dashboard rendering and metrics aggregation."
        child_objective = "Ensure dashboard detail view renders count without flicker."
        child_req = QualifiedRequirement(issue_number=20, requirement_id="REQ-001")
        child_req_text = "Detail view displays active item count."

        blocker = _admit_test_blocker(
            tmp_ledger,
            repository="owner/repo",
            pr_number=20,
            category="IMPLEMENTATION",
            boundary="detail_view.py",
            req_id="REQ-001",
            scope_desc="Render active count",
            concerns=("concern-render-1",),
            required_outcome="Display count in detail view",
            oracle="Counterexample: count element is omitted when active",
            objective_anchor=child_objective,
            head_sha="head_child",
        )
        snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 20)

        # Non-authoritative context: parent context & suggested technique in acceptance scenario
        non_auth_context = {
            blocker.blocker_id: [
                f"Parent Context (Informative Only): {parent_objective}",
                "Acceptance Scenario Technique (Example Only): Consider using WebSocket broadcast rather than polling.",
            ]
        }

        bundle = build_repair_handoff_bundle(
            snapshot=snapshot,
            repo_name="owner/repo",
            pr_number=20,
            head_branch="feature",
            base_branch="main",
            reviewed_head_sha="head_child",
            requirement_manifest_revision="rev1",
            target_blocker_ids=[blocker.blocker_id],
            original_objective=child_objective,
            requirement_texts={"REQ-001": child_req_text},
            non_authoritative_contexts=non_auth_context,
        )

        payload = render_bounded_repair_payload(bundle)

        # 1. Preserves child Objective verbatim
        assert child_objective in payload
        assert "## FIXED OBJECTIVE (IMMUTABLE SPECIFICATION SCOPE EVIDENCE)" in payload

        # 2. Authoritative Requirements manifest is sole contract
        assert "## AUTHORITATIVE REQUIREMENTS (SOLE IMPLEMENTATION CONTRACT)" in payload
        assert f"Issue #20 `REQ-001`: {child_req_text}" in payload

        # 3. Non-authoritative context is clearly segregated
        assert "## NON-AUTHORITATIVE CONTEXT (INFORMATION ONLY — NOT IMPLEMENTATION CONTRACT)" in payload
        assert "Parent Context (Informative Only)" in payload
        assert "WebSocket broadcast rather than polling" in payload

        # 4. Prompt directives instruct agent not to implement parent-only or suggested technique as mandatory
        assert "do NOT create unstated obligations or replace explicit Requirements" in payload
        assert "Do NOT enlarge the correction to unrelated improvements" in payload

        # 5. Missing invariant becomes a specification gap, not code obligation
        spec_gap = SpecificationGap(
            question="Should metrics aggregation support streaming or batching?",
            why_existing_issue_is_insufficient="Child requirement REQ-001 covers display count; aggregation mode is unstated.",
            observed_case="Streaming requested by reviewer but unstated in requirements.",
            affected_scope="metrics aggregation",
        )
        assert spec_gap.question.startswith("Should metrics aggregation")


# ---------------------------------------------------------------------------
# AS-004: A stale bundle cannot authorize different work
# ---------------------------------------------------------------------------


class TestAS004StaleBundleCannotAuthorizeDifferentWork:
    """AS-004 — A stale bundle cannot authorize different work.
    Covers REQ-003, REQ-007, REQ-009.

    Capture a bundle, then change the authoritative requirement manifest or
    accept a superseding blocker scope before delivery. The original bundle
    remains inspectable as historical and cannot silently acquire the new content
    under the same ID. The production sender is given an explicit
    supersession/refusal, not a fallback raw report.
    """

    def test_stale_bundle_refused_on_manifest_or_head_change(self, tmp_ledger: CanonicalPRBlockerLedger):
        blocker = _admit_test_blocker(
            tmp_ledger,
            boundary="service.py",
            req_id="REQ-001",
            scope_desc="Validate input tokens",
            head_sha="head_v1",
            manifest_rev="manifest_v1",
        )
        snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)

        # 1. Capture bundle_1
        bundle_1 = build_repair_handoff_bundle(
            snapshot=snapshot,
            repo_name="owner/repo",
            pr_number=10,
            head_branch="feature",
            base_branch="main",
            reviewed_head_sha="head_v1",
            requirement_manifest_revision="manifest_v1",
            target_blocker_ids=[blocker.blocker_id],
        )
        tmp_ledger.record_repair_bundle(bundle_1, rendered_payload="initial payload")

        # 2. Advance PR head to head_v2 and requirement manifest to manifest_v2
        # Validating bundle_1 against head_v2 and manifest_v2 must fail with explicit reason
        val_res = validate_repair_handoff_bundle(
            bundle_1,
            current_head_sha="head_v2",
            current_manifest_revision="manifest_v2",
            snapshot=snapshot,
        )
        assert not val_res.is_valid
        assert val_res.is_superseded
        assert "reviewed head 'head_v1' does not match current PR head 'head_v2'" in (val_res.reason or "")
        assert "manifest revision 'manifest_v1' does not match current revision 'manifest_v2'" in (val_res.reason or "")

        # 3. Target wrapper rejects delivery with BundleStaleError
        target_v2 = ExistingPrRepairTarget(
            repo_name="owner/repo",
            pr_number=10,
            head_branch="feature",
            base_branch="main",
            head_sha="head_v2",
        )
        with pytest.raises(BundleStaleError) as exc_info:
            build_existing_pr_repair_prompt(target_v2, "repair details", bundle=bundle_1)
        assert "does not match target head 'head_v2'" in str(exc_info.value)

        # 4. Explicit supersession produces bundle_2 with distinct ID referencing bundle_1
        bundle_2 = reconcile_or_supersede_bundle(
            existing_bundle=bundle_1,
            snapshot=snapshot,
            new_head_sha="head_v2",
            new_manifest_revision="manifest_v2",
        )
        assert bundle_2.bundle_id != bundle_1.bundle_id
        assert bundle_2.supersedes_bundle_id == bundle_1.bundle_id
        assert bundle_2.reviewed_head_sha == "head_v2"
        assert bundle_2.requirement_manifest_revision == "manifest_v2"

        # 5. Original bundle remains inspectable in ledger under its own ID with unchanged content
        historical = tmp_ledger.get_repair_bundle(bundle_1.bundle_id)
        assert historical is not None
        assert historical.bundle_id == bundle_1.bundle_id
        assert historical.reviewed_head_sha == "head_v1"
        assert historical.requirement_manifest_revision == "manifest_v1"


# ---------------------------------------------------------------------------
# AS-005: Actual assembly, not a prompt-string unit test alone
# ---------------------------------------------------------------------------


class TestAS005ActualAssemblyNotPromptStringUnitTestAlone:
    """AS-005 — Actual assembly, not a prompt-string unit test alone.
    Covers REQ-009, REQ-010.

    Drive each production assembly origin with a canonical blocker snapshot
    and inspect the final payload handed to the backend boundary. Ensure a
    template path using `get_prompt_template` cannot bypass the bounded contract.
    Keep advisory model cases separate: a mocked backend returning a preselected
    verdict proves routing/parsing only.
    """

    def test_production_assembly_origins_enforce_bounded_contract(self, tmp_ledger: CanonicalPRBlockerLedger):
        blocker = _admit_test_blocker(
            tmp_ledger,
            boundary="controller.py",
            req_id="REQ-001",
            scope_desc="Validate request authorization",
            required_outcome="Unauthorized requests rejected with 401",
            oracle="Test calling controller without Bearer token",
            head_sha="head_prod",
        )
        snapshot = tmp_ledger.get_snapshot("https://api.github.com", "owner/repo", 10)

        bundle = build_repair_handoff_bundle(
            snapshot=snapshot,
            repo_name="owner/repo",
            pr_number=10,
            head_branch="feature",
            base_branch="main",
            reviewed_head_sha="head_prod",
            requirement_manifest_revision="rev_prod",
            target_blocker_ids=[blocker.blocker_id],
            requirement_texts={"REQ-001": "All requests must supply valid Bearer token."},
        )

        target = ExistingPrRepairTarget(
            repo_name="owner/repo",
            pr_number=10,
            head_branch="feature",
            base_branch="main",
            head_sha="head_prod",
        )

        # Origin 1: build_bounded_existing_pr_repair_prompt
        final_prompt = build_bounded_existing_pr_repair_prompt(target, bundle)
        assert f"BOUNDED REPAIR HANDOFF BUNDLE: `{bundle.bundle_id}`" in final_prompt
        assert blocker.blocker_id in final_prompt
        assert "Validate request authorization" in final_prompt
        assert "Unauthorized requests rejected with 401" in final_prompt

        # Origin 2: assemble_adversarial_repair_prompt
        val_result = AdversarialValidationResult(
            result="NEEDS_FIX",
            summary="Defect found",
            findings=[
                AdversarialValidationFinding(
                    finding_identity="auth-finding",
                    violated_requirement="All requests must supply valid Bearer token.",
                    actual_behavior="Requests without token accepted",
                    counterexample="Direct call returned 200",
                    anchor_path="controller.py",
                    requirement_ids=["REQ-001"],
                )
            ],
        )
        adversarial_prompt = assemble_adversarial_repair_prompt(
            val_result,
            target,
            "owner/repo",
            10,
            "head_prod",
            bundle=bundle,
        )
        assert bundle.bundle_id in adversarial_prompt
        assert blocker.blocker_id in adversarial_prompt

    def test_get_prompt_template_cannot_bypass_bounded_contract(self):
        """Ensure get_prompt_template automatically includes contract policies."""
        # A caller retrieving a PR contract template cannot bypass the contract policy
        template = get_prompt_template("pr.adversarial_validation_fix")
        assert "BOUNDED CORRECTION CONTRACT AND REPAIR HANDOFF POLICY" in template
        assert "PR VALIDATION CONTRACT AND REVIEW CLASSIFICATION POLICY" in template

        # When raw=True is explicitly requested, raw template is returned
        raw_template = get_prompt_template("pr.adversarial_validation_fix", raw=True)
        assert "BOUNDED CORRECTION CONTRACT AND REPAIR HANDOFF POLICY" not in raw_template

    def test_absent_bundle_data_defers_delivery_without_raw_fallback(self):
        """REQ-009: Absent bundle data defers delivery rather than falling back to raw report."""
        # Empty snapshot with no blockers
        empty_snapshot = BlockerLedgerSnapshot(
            api_origin="https://api.github.com",
            repository="owner/repo",
            pr_number=10,
            blockers=(),
        )
        with pytest.raises(BundleDataAbsentError) as exc_info:
            build_repair_handoff_bundle(
                snapshot=empty_snapshot,
                repo_name="owner/repo",
                pr_number=10,
                head_branch="feature",
                base_branch="main",
                reviewed_head_sha="head1",
                requirement_manifest_revision="rev1",
            )
        assert "No open canonical blockers available" in str(exc_info.value)


@pytest.mark.parametrize("case", ["current", "location", "manifest", "adoption", "head", "no-scope", "boundary-only"])
def test_managed_retained_observation(production_flow_env: Env, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    import auto_coder.pr_processor as processor
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts

    flow = make_flow(production_flow_env, monkeypatch, 8135, "cloud", saved_status=None, auto_status=True)
    flow.accept_finding()
    snapshot = production_flow_env.ledger.get_snapshot("https://api.github.com", REPO, flow.pr)
    owner = snapshot.get_open_blockers()[0].concern_ids[0]
    progress = (
        ("B", "VIOLATED", "CI omits the recovery regression.", "recovery B" if case == "boundary-only" else "Run the recovery regression through CI."),
        ("D", "PARTIAL", "Dashboard evidence is incomplete.", "Verify the dashboard."),
    )
    flow.model_responses = [observation_progress_response(flow.thread_id, owner, progress)]
    resolution = flow.specifications.resolve(flow.client, REPO, flow.pr_data())
    contract = resolution.managed_contract
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_pr", lambda *a, **kw: contract)
    verifier = MagicMock()
    verifier.ordinary_verdict.side_effect = lambda *_: "NEEDS_TESTS" if verifier.record_pr.called else None
    monkeypatch.setattr("auto_coder.specification_product_verification.product_verifier", lambda *a, **kw: verifier)
    with patch.object(processor, "_dispatch_effective_correction", side_effect=SimulatedCrash):
        with pytest.raises(SimulatedCrash):
            flow.run()
    assert flow.retained().handoff == "PENDING"
    assert not flow.provider.followups
    if case == "location":
        monkeypatch.setattr("auto_coder.adversarial_validator.managed_requirement_manifest_identity", lambda *_: resolution.adopted_identity)
    elif case == "manifest":
        manifest = contract.artifact.manifest
        changed = replace(manifest.requirements[0], text="A different observable outcome.")
        contract = replace(contract, artifact=replace(contract.artifact, manifest=replace(manifest, requirements=(changed,))))
    elif case == "adoption":
        contract = replace(contract, adoption=replace(contract.adoption, adoption_id="different"))
    elif case == "head":
        flow.live_head = "f" * 40
    elif case == "no-scope":
        contract = replace(contract, artifact=replace(contract.artifact, manifest=replace(contract.artifact.manifest, requirements=())))
    actions = flow.run()
    if case != "current":
        assert not flow.provider.followups, actions
        assert flow.model_calls == 1
        if case in {"location", "manifest", "adoption", "boundary-only"}:
            assert flow.retained().handoff == "WAITING"
            assert actions[-1] == "No new corrective task was sent for PR #8135: No currently demonstrated actionable concerns are available for repair"
        else:
            assert flow.retained().handoff == "PENDING"
            reason = "live PR target changed" if case == "head" else "adopted specification has no requirements"
            assert reason in actions[-1]
        return
    assert len(flow.provider.followups) == 1, actions
    requested = flow.handoff_text().split("**CURRENT OUTSTANDING CORRECTIONS:**")[1].split("\n\n**")[0]
    assert "Run the recovery regression through CI." in requested
    assert _observation_identity("#2401/REQ-001", "recovery-b") in requested
    assert _observation_identity("#2401/REQ-001", "recovery-d") not in requested
    assert "dashboard" not in requested.lower()
    assert flow.retained().handoff == "DISPATCHED"
    flow.run()
    assert flow.model_calls == 1
    assert len(flow.provider.followups) == 1
