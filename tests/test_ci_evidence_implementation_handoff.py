"""Synthetic functional-readiness CI through public PR processing to transport.

Provider/API responses are deterministic boundaries. The actual observer, scoped
collector, prompt assembly, native structured parser, canonical publication,
effective decision, dedupe and send orchestration run in isolated stores.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

import pytest

from auto_coder.adversarial_validator import IssueRequirement
from auto_coder.automation_config import AutomationConfig
from auto_coder.util.github_action import _check_github_actions_status
from tests.test_accepted_finding_bridge import REPO, Env, _context, env
from tests.test_ci_review_evidence import NativeCI, _payload
from tests.test_effective_decision_pr_flow import Flow, flow_env, make_flow

REQUIREMENT = "The readiness command must propagate a failed Firefox startup as nonzero before announcing ready."
CITATION = "https://github.com/owner/repo/actions/runs/10/job/100"
FACT = "Attempt 1 observed Firefox startup exit 1 followed by readiness exit 0."


@dataclass
class HandoffCase:
    flow: Flow
    condition: str
    message: str = ""


@pytest.fixture(params=[("cloud", "actionable"), ("local", "actionable"), ("cloud", "diagnostic"), ("local", "diagnostic"), ("cloud", "stale"), ("local", "stale")], ids=lambda item: "-".join(item))
def handoff_case(flow_env: Env, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> HandoffCase:
    origin, condition = request.param
    context = _context()
    context.requirement_manifest_mode = "explicit-contract"
    monkeypatch.setattr("tests.test_accepted_finding_bridge._context", lambda: replace(context))
    flow = make_flow(flow_env, monkeypatch, 7, origin, saved_status=None, auto_status=True, requirement_text=REQUIREMENT)
    native = NativeCI()
    native.run.update(head_sha=flow.head, pull_requests=[{"number": flow.pr, "head": {"sha": flow.head}}])
    native.jobs[0]["head_sha"] = flow.head
    native.log = "Synthetic functional readiness fixture\nFirefox startup exit=1\nreadiness exit=0\n" + "CI_TEXT_MUST_STAY_LOCAL\n" * 300
    flow.client.api_for.side_effect = native.api_for
    monkeypatch.setattr(flow, "_ci_results", lambda: lambda repo, pr, config, *_a, **_kw: _check_github_actions_status(repo, pr, config, native))
    root = flow_env.tmp / "private-ci-files"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("AUTO_CODER_LOCAL_CI_EVIDENCE_DIR", str(root))
    finding = {
        "requirement_id": "#2401/REQ-001",
        "finding_identity": "firefox-readiness-exit",
        "correction_identity": "readiness-propagation",
        "violated_requirement": REQUIREMENT,
        "evidence_classification": "DEMONSTRATED",
        "reachability": "The supported readiness command invokes Firefox startup.",
        "required_behavior": "Propagate unsuccessful Firefox startup before reporting ready.",
        "actual_behavior": "The readiness command continues after unsuccessful browser startup.",
        "evidence": f"{CITATION} — {FACT} A focused regression must assert nonzero readiness after failed startup.",
        "counterexample": "Firefox startup fails but the caller receives a successful readiness result.",
        "test_gap": "No assertion crosses the readiness command boundary on failed startup.",
        "suggested_regression_scenario": "Run the supported readiness command with unsuccessful startup and assert a nonzero result.",
        "anchor_path": "src/state.py",
        "anchor_line": 40,
        "anchor_side": "RIGHT",
    }
    payload = {"result": "NEEDS_FIX", "summary": "Functional readiness failure propagation is missing.", "findings": [finding], "requirement_coverage": [{"requirement_id": "#2401/REQ-001", "status": "VIOLATED", "evidence": finding["counterexample"]}]}
    if condition == "diagnostic":
        payload = {
            "result": "INCONCLUSIVE",
            "summary": "The captured job does not establish the requested readiness condition.",
            "findings": [],
            "requirement_coverage": [{"requirement_id": "#2401/REQ-001", "status": "UNVERIFIED", "evidence": "Execution condition not established."}],
            "decision_critical_evidence_gaps": [{"requirement_id": "#2401/REQ-001", "evidence_needed": "Functional readiness assertion under the specified condition.", "recovery_attempts": ["Inspected the captured native job."]}],
        }
    flow.model_responses = [json.dumps(payload)]
    return HandoffCase(flow, condition)


def test_public_ci_observation_to_implementation_transport(handoff_case: HandoffCase) -> None:
    flow = handoff_case.flow
    actions = flow.run(public_origin=True, thread_gate_enabled=False, on_review=(lambda: setattr(flow, "live_head", "e" * 40)) if handoff_case.condition == "stale" else None)
    assert flow.model_calls == 1, actions
    evidence = _payload(flow.review_prompts[0])["job_execution_evidence"]
    assert evidence["admitted_head_sha"] == flow.head
    job = evidence["runs"][0]["jobs"][0]
    assert job["local_file"]["complete"] is True and job["log"] == ""
    assert "CI_TEXT_MUST_STAY_LOCAL" not in flow.review_prompts[0]
    assert "CI_TEXT_MUST_STAY_LOCAL" not in json.dumps(flow.reviews)
    assert "private-ci-files" not in json.dumps(flow.reviews)
    if handoff_case.condition != "actionable":
        assert flow.handoffs == 0, actions
        assert not flow.provider.followups
        assert not flow.local_executions
        assert all(review["event"] != "REQUEST_CHANGES" for review in flow.reviews)
    else:
        assert flow.handoffs == 1, actions
        handoff_case.message = flow.handoff_text()
        assert [review["event"] for review in flow.reviews] == ["REQUEST_CHANGES"]
        assert flow.head in handoff_case.message
        assert "Issue #2401 `REQ-001`" in handoff_case.message
        assert "CI_TEXT_MUST_STAY_LOCAL" not in handoff_case.message
        assert "private-ci-files" not in handoff_case.message
        assert job["local_file"]["log"] not in handoff_case.message
        assert job["local_file"]["manifest"] not in handoff_case.message
        assert CITATION in handoff_case.message
        assert FACT in handoff_case.message
        assert "A focused regression must assert nonzero readiness after failed startup." in handoff_case.message
        flow.run(public_origin=True, thread_gate_enabled=False)
        assert flow.handoffs == 1 and flow.model_calls == 1
    flow.merge.assert_not_called()


def test_current_diagnostic_evidence_is_private_bounded_and_non_authoritative(monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_coder.bounded_repair_bundle import BoundedBlockerHandoff, RepairHandoffBundle, render_bounded_repair_payload

    monkeypatch.setenv("CI_HANDOFF_TEST_TOKEN", "synthetic-private-credential")
    text = f"{CITATION} — {FACT}\nCredential synthetic-private-credential\nSee /tmp/private-ci-files/log.txt\nfile:///private/result.json\n.agent-tmp/report.json\nhttps://private.example/artifact\n2026-01-01T00:00:00Z RAW_CI_ROW\n"
    blocker = BoundedBlockerHandoff(blocker_id="functional-blocker", reviewed_head_sha="a" * 40, current_evidence=text, required_corrective_outcome="Propagate unsuccessful startup.")
    bundle = RepairHandoffBundle(repo_name=REPO, reviewed_head_sha="a" * 40, blockers=(blocker,))
    rendered = render_bounded_repair_payload(bundle)
    assert CITATION in rendered and FACT in rendered
    assert "Credential [REDACTED]" in rendered
    assert "private-ci-files" not in rendered and "file:///" not in rendered
    assert ".agent-tmp" not in rendered and "private.example" not in rendered
    assert "RAW_CI_ROW" not in rendered and "synthetic-private-credential" not in rendered
    assert "not additional correction scope" in rendered
    for changed in (replace(blocker, evidence_availability="UNKNOWN"), replace(blocker, reviewed_head_sha="b" * 40)):
        payload = render_bounded_repair_payload(replace(bundle, blockers=(changed,)))
        assert CITATION not in payload and FACT not in payload
        assert "Propagate unsuccessful startup." in payload

    unbound = render_bounded_repair_payload(replace(bundle, reviewed_head_sha="", blockers=(replace(blocker, reviewed_head_sha=""),)))
    assert CITATION not in unbound and FACT not in unbound
    assert "Propagate unsuccessful startup." in unbound


@pytest.mark.parametrize("transition_head", ["", "b" * 40, "a" * 40])
def test_bundle_does_not_relabel_historical_evidence_as_current(transition_head: str) -> None:
    from auto_coder.bounded_repair_bundle import build_repair_handoff_bundle, render_bounded_repair_payload
    from auto_coder.canonical_pr_blocker_ledger import BlockerLedgerSnapshot, BlockerSnapshot, BlockerTransitionRecord, QualifiedRequirement

    blocker = BlockerSnapshot(
        blocker_id="functional-blocker", category="IMPLEMENTATION", qualified_requirements=(QualifiedRequirement(2401, "REQ-001"),), required_correction_outcome="Propagate unsuccessful startup.", transitions=(BlockerTransitionRecord(reviewed_head_sha=transition_head, evidence=FACT),)
    )
    snapshot = BlockerLedgerSnapshot(blockers=(blocker,))
    bundle = build_repair_handoff_bundle(snapshot=snapshot, repo_name=REPO, pr_number=7, head_branch="work", base_branch="main", reviewed_head_sha="a" * 40, requirement_manifest_revision="synthetic-contract", target_blocker_ids=[blocker.blocker_id])
    assert (FACT in render_bounded_repair_payload(bundle)) is (transition_head == "a" * 40)
    assert bundle.blockers[0].required_corrective_outcome == "Propagate unsuccessful startup."
