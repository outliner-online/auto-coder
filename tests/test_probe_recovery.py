"""Exercise a real ordinary review attempt with a controlled reviewer and Decisions transport."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, replace

import httpx
import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.git_utils import git_commit_with_retry
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from auto_coder.review_capture.context import bind_review_context
from auto_coder.reviewer_followup import ReviewerFollowup
from auto_coder.validation_runners import ValidationRunnerProfile
from tests.probe_admission_support import answer, assessment, probe_runtime  # noqa: F401
from tests.test_verification_probes import _answer, _git, _request, _review, repository  # noqa: F401

pytestmark = pytest.mark.usefixtures("_use_real_commands")

RID = "REQ-001"
SOURCE = "raise ValueError('FIRST_PROPOSAL_NEVER_LAUNCHED')"
CITATION = {"path": "src/sample_target/__init__.py", "line": 1, "quote": "VALUE = 42"}


def decision(probability):
    data = answer()
    data["answers"][0]["probability"] = probability
    return httpx.Response(200, json=data)


class Reviewer:
    def __init__(self, method="static", proposal=None, *, quote="VALUE = 42", final=None):
        self.method = method
        self.proposal = proposal if proposal is not None else {RID: CITATION}
        self.quote = quote
        self.final = final
        self.turns = []
        self.ids = {}
        self.committed_test = None
        self.prompts = []

    def __call__(self, session, prompt, **kwargs):
        self.prompts.append(prompt)
        if "Episode ID " not in prompt and not self.turns:
            self.turns.append("rereview")
            return _answer(_request(SOURCE))
        if "Choose one alternative" in prompt:
            self.turns.append("recovery")
            self.ids = {"episode_id": re.search(r"Episode ID ([0-9a-f]+)", prompt)[1], "alternative_id": re.search(r"Alternative ID ([0-9a-f]+)", prompt)[1]}
            if isinstance(self.proposal, Exception):
                raise self.proposal
            return json.dumps(dict(self.ids, method=self.method, proposal=self.proposal))
        self.turns.append("adjudication")
        if isinstance(self.final, Exception):
            raise self.final
        resolution = dict(self.ids, evidence={RID: {"quote": self.quote, "committed_test": self.committed_test}})
        if self.final is not None:
            return self.final(resolution) if callable(self.final) else self.final
        return _answer(probe_resolution=resolution, requirement_coverage=[{"requirement_id": RID, "status": "VERIFIED", "evidence": f"Read {self.quote} in the admitted checkout. This establishes the requested behavior."}])


def review(repository, scenario, reviewer, **kwargs):
    root, subject = repository
    attempts = AdversarialValidationAttemptRepository(subject.repository, root.parent / "attempts.json")
    attempt = attempts.start(subject.pr_number, subject.head_sha)
    with bind_review_context(f"review-{attempt.sequence}", subject.repository, "pr", str(subject.pr_number), "ordinary", subject.head_sha):
        result, _, manager = _review(repository, config=scenario.config, request=_request(SOURCE), followup=reviewer, attempt=ReviewerFollowup(attempts, attempt.attempt_id), **kwargs)
    attempts.finish(attempt.attempt_id, result.result)
    result.attempt_id, result.attempt_sequence = attempt.attempt_id, attempt.sequence
    assert manager.continue_session.call_count == len(reviewer.turns)
    for turn, call in zip(reviewer.turns, manager.continue_session.call_args_list, strict=True):
        assert bool(call.kwargs.get("single_delivery")) == (turn in {"recovery", "adjudication"})
    receipt = result.verification_execution
    assert receipt is not None, result
    state = receipt.episode
    assert state and (state.repository, state.pr_number, state.head_sha, state.base_sha, state.validation_snapshot) == (subject.repository, subject.pr_number, subject.head_sha, subject.base_sha, subject.validation_snapshot)
    assert (state.attempt_id, state.review_id, state.requirement_ids) == (attempt.attempt_id, f"review-{attempt.sequence}", (RID,))
    assert state.candidates[0].parent_id == state.episode_id
    assert state.candidates[0].admission.attempt_id == attempt.attempt_id
    if state.recovery_consumed:
        assert state.alternative_parent == state.candidates[0].candidate_id
        assert state.alternative_id == reviewer.ids["alternative_id"] and state.episode_id == reviewer.ids["episode_id"]
    return result, state


@pytest.mark.parametrize("transport,expected", [("denied", "DENY"), ("uncertain", "UNCERTAIN"), ("api", "ERROR"), ("unavailable", "ALLOW")])
def test_correlated_static_evidence_with_fresh_attempt_and_no_execution(repository, assessment, transport, expected):
    def reply(request):
        if transport == "api":
            raise httpx.ReadTimeout("interrupted")
        return decision({"denied": 0.01, "uncertain": 0.6, "unavailable": 1.0}[transport])

    assessment.respond = reply
    reviewer = Reviewer()
    result, state = review(repository, assessment, reviewer)
    assert reviewer.turns == ["recovery", "adjudication"]
    assert result.is_pass, (result.result, result.summary, result.diagnostic_reason, state)
    assert state.candidates[0].admission.classification == expected
    assert state.recovery_consumed and state.execution_consumed is False and state.started is False
    assert state.disposition == "recovered" and state.evidence_accepted and state.evidence_digest
    assert state.alternative_method == "static" and state.adjudication_status == "completed"
    assert len(assessment.calls) == 1
    serialized = serialize_ordinary_result(result)
    assert "FIRST_PROPOSAL_NEVER_LAUNCHED" not in serialized and "test-only-evaluation-transport" not in serialized
    restored = deserialize_ordinary_result(serialized)
    assert restored.is_pass and restored.verification_execution.episode == state and not restored.verification_probe
    assert len(assessment.calls) == 1
    _, later = review(repository, assessment, Reviewer())
    assert later.episode_id != state.episode_id and later.attempt_id != state.attempt_id
    assert len(assessment.calls) == 2


@pytest.mark.parametrize("failure", ["duplicate", "second_refusal", "lost", "invalid", "wrong_behavior", "wrong_target", "bad_citation", "invalid_native", "unlinked", "unsubstantiated", "third", "adjudication"])
def test_invalid_or_exhausted_alternative_never_reopens_the_original_budget(repository, assessment, failure):
    assessment.respond = lambda request: decision(0.01)
    replacement = _request("print('DISTINCT_SECOND_PROPOSAL')")
    reviewer = Reviewer("probe", asdict(replacement))
    if failure == "duplicate":
        reviewer.proposal = asdict(_request(SOURCE))
    if failure == "lost":
        reviewer.proposal = RuntimeError("answer lost")
    if failure == "invalid":
        reviewer.proposal = {"unknown": True}
    if failure == "wrong_behavior":
        reviewer.proposal["intended_behavior"] = "Something else"
    if failure == "wrong_target":
        reviewer.proposal["target_code"] = "unrelated"
    if failure == "bad_citation":
        reviewer = Reviewer(proposal={RID: dict(CITATION, line=500)})
    if failure == "invalid_native":
        reviewer = Reviewer("native", "../probe.py")
    if failure == "unlinked":
        reviewer = Reviewer(final=_answer())
    if failure == "unsubstantiated":
        reviewer = Reviewer(quote="VALUE = 44")
    if failure == "third":
        reviewer.final = _answer(_request("print('third')"))
    if failure == "adjudication":
        reviewer.final = RuntimeError("No final adjudication")
    result, state = review(repository, assessment, reviewer)
    assert reviewer.turns == ["recovery", "adjudication"]
    expected = 2 if failure in {"second_refusal", "third", "adjudication"} else 1
    assert len(assessment.calls) == len(state.candidates) == expected
    assert not result.is_pass and not result.findings and not result.open_test_oracle_gaps
    assert not any(entry.status == "VERIFIED" for entry in result.requirement_coverage)
    assert state.recovery_consumed and state.execution_consumed is False and state.started is False
    assert not state.evidence_accepted and state.disposition == ("unknown" if failure in {"third", "adjudication"} else "unrecovered")
    if expected == 2:
        a, b = state.candidates
        assert b.parent_id == a.candidate_id and state.alternative_id == b.candidate_id
        assert a.admission.invocation_id != b.admission.invocation_id and a.admission.source_digest != b.admission.source_digest
        assert a.admission.classification == b.admission.classification == "DENY"
    payload = serialize_ordinary_result(result)
    assert "FIRST_PROPOSAL_NEVER_LAUNCHED" not in payload and "DISTINCT_SECOND_PROPOSAL" not in payload
    assert deserialize_ordinary_result(payload).verification_execution.episode == state


@pytest.mark.parametrize("requirement", ["Add a committed regression test for the answer.", "Provide a negative control.", "The PR must contain permanent regression coverage."])
def test_static_production_citation_cannot_replace_required_committed_test(repository, assessment, requirement):
    assessment.respond = lambda request: decision(0.01)
    result, episode = review(repository, assessment, Reviewer(), requirement_text=requirement)
    assert not result.is_pass and episode.disposition == "unrecovered"
    assert not result.needs_fix and not result.needs_tests
    assert result.requirement_coverage[0].status == "UNVERIFIED"


def test_real_native_alternative_uses_configured_runner_without_materializing_refusal(repository, assessment):
    root, subject = repository
    tests = root / "tests"
    tests.mkdir()
    script = tests / "check.py"
    script.write_text("from pathlib import Path\nassert Path('src/sample_target/__init__.py').read_text().strip() == 'VALUE = 42'\nprint('committed answer observed')\n")
    _git(root, "add", "tests")
    assert git_commit_with_retry("Commit the native evidence", cwd=str(root), allow_repair=False).success
    subject = replace(subject, head_sha=_git(root, "rev-parse", "HEAD"))
    assessment.respond = lambda request: httpx.Response(503)
    assessment.config.VALIDATION_RUNNER_PROFILES = (ValidationRunnerProfile("native", (sys.executable, "-B"), "tests", (".py",), ".", "none", "none", 15, ()),)
    reviewer = Reviewer("native", "tests/check.py", quote="committed answer observed")
    result, state = review((root, subject), assessment, reviewer)
    assert result.is_pass and state.disposition == "recovered", (result, state)
    assert state.recovery_consumed and state.execution_consumed and state.started and state.completed and state.returncode == 0
    assert state.candidates[0].admission.classification == "ERROR" and state.candidates[0].started is False
    assert result.verification_execution.command == (sys.executable, "-B", "tests/check.py")
    restored = deserialize_ordinary_result(serialize_ordinary_result(result))
    assert restored.is_pass and restored.verification_execution.episode == state
    assert not restored.native_recovery_request and not restored.dynamic_check_requested
    assert result.verification_execution.requirement_ids == (RID,)
    assert result.verification_execution.validation_snapshot == state.validation_snapshot
    for fault in ["target", "stage", "snapshot", "dropped", "lost"]:
        payload = json.loads(serialize_ordinary_result(result))
        receipt = payload["verification_execution"]
        if fault == "target":
            receipt["requested_target"] = "tests/elsewhere.py"
        elif fault == "stage":
            receipt["error_stage"] = "target_selection"
        elif fault == "snapshot":
            receipt["validation_snapshot"] = "unrelated"
        else:
            receipt.pop("episode")
            payload["dynamic_check_requested"] = "tests/check.py"
            if fault == "lost":
                receipt["adjudication_status"] = "pending"
        invalid = deserialize_ordinary_result(json.dumps(payload))
        assert not invalid.is_pass and invalid.verification_execution.episode.disposition == "unknown"
        assert not invalid.dynamic_check_requested and not invalid.native_recovery_request
    assert len(assessment.calls) == 1 and reviewer.turns == ["recovery", "adjudication"]
    assert _git(root, "status", "--porcelain") == ""
    assert not (root / ".agent-tmp/verification-probes").exists()


def counterexample(resolution):
    quote = resolution["evidence"][RID]["quote"]
    return _answer(
        result="NEEDS_FIX",
        summary="The committed export differs from the required value.",
        requirement_coverage=[{"requirement_id": RID, "status": "VIOLATED", "evidence": f"The module returns {quote}"}],
        probe_resolution=resolution,
        findings=[
            {
                "requirement_id": RID,
                "finding_identity": "incorrect-answer",
                "correction_identity": "answer",
                "violated_requirement": "Return the committed answer 43.",
                "evidence_classification": "DEMONSTRATED",
                "reachability": "The public sample_target package exposes VALUE directly on import.",
                "required_behavior": "Return 43 to callers importing VALUE.",
                "actual_behavior": "Callers get 42 at the PR head.",
                "evidence": f"The committed module initializes the export once and the observation is {quote}.",
                "counterexample": "Given a fresh application, when it imports VALUE, it obtains 42 but the Requirement specifies 43.",
                "anchor_path": "src/sample_target/__init__.py",
                "anchor_line": 1,
                "anchor_side": "RIGHT",
            }
        ],
    )


def test_adjudicated_counterexample_counts_as_recovery_despite_failing_implementation(repository, assessment):
    assessment.respond = lambda request: decision(0)
    result, episode = review(repository, assessment, Reviewer(final=counterexample), requirement_text="Return the committed answer 43.")
    assert result.needs_fix and episode.evidence_accepted, (result, episode)
    assert episode.disposition == "recovered" and not result.allows_auto_merge


@pytest.mark.parametrize("interruption", ["completed", "lost", "missing", "incomplete", "bad_parent", "no_evidence", "missing_disposition", "conflicting_start", "false_original", "changed_requirements", "changed_snapshot", "missing_behavior", "unreported_exit"])
def test_deferred_restart_keeps_identity_and_cannot_reopen_budget(repository, assessment, tmp_path, interruption):
    from auto_coder.deferred_pr_validation import DeferredPRValidationStore
    from tests.test_deferred_pr_validation_store import proposal

    assessment.respond = lambda request: decision(0.01)
    result, episode = review(repository, assessment, Reviewer())
    original = proposal(result, repository=episode.repository, pr_number=episode.pr_number, review_id=episode.review_id, head_sha=episode.head_sha, base_sha=episode.base_sha, validation_snapshot=episode.validation_snapshot)
    payload = json.loads(original.result_payload)
    receipt = payload["verification_execution"]
    if interruption == "lost":
        receipt["episode"].update(disposition="open", adjudication_status="pending")
        receipt["adjudication_status"] = "pending"
    if interruption == "missing":
        receipt.pop("episode")
        receipt["adjudication_status"] = "pending"
    if interruption == "incomplete":
        receipt["episode"].pop("execution_consumed")
    if interruption == "bad_parent":
        receipt["episode"]["alternative_parent"] = "foreign"
    if interruption == "no_evidence":
        receipt["episode"]["evidence_digest"] = ""
    if interruption == "missing_disposition":
        receipt["episode"].pop("disposition")
        receipt["episode"].pop("evidence_accepted")
    if interruption == "conflicting_start":
        receipt["episode"]["candidates"][0]["admission"]["generated_started"] = True
    if interruption == "false_original":
        receipt["episode"]["disposition"] = "original"
    if interruption == "changed_requirements":
        receipt["episode"]["requirement_ids"] = ["REQ-099"]
    if interruption == "changed_snapshot":
        receipt["validation_snapshot"] = "unrelated"
    if interruption == "missing_behavior":
        receipt["episode"].pop("behavior_digest")
    if interruption == "unreported_exit":
        receipt["episode"]["candidates"][0]["returncode"] = 0
    record = replace(original, result_payload=json.dumps(payload))
    path = tmp_path / "retained.json"
    DeferredPRValidationStore(episode.repository, path).retain(record)
    reopened = DeferredPRValidationStore(episode.repository, path).load(episode.pr_number)
    restored = reopened.restore_result()
    state = restored.verification_execution.episode
    if interruption == "completed":
        assert state == episode and restored.is_pass
    else:
        assert state.disposition == "unknown" and state.evidence_accepted is None and not restored.is_pass
    if interruption != "missing":
        assert state.episode_id == episode.episode_id and state.attempt_id == episode.attempt_id and state.recovery_consumed
    else:
        assert state.recovery_consumed is None and state.execution_consumed is None
    assert not restored.verification_probe and not restored.dynamic_check_requested and not restored.native_recovery_request
    assert len(assessment.calls) == 1


@pytest.mark.parametrize("identity", ["attempt_id", "review_id", "head_sha", "validation_snapshot"])
def test_deferred_recovery_rejects_different_native_identity(repository, assessment, identity):
    from auto_coder.deferred_pr_validation import DeferredPRValidationStateError
    from tests.test_deferred_pr_validation_store import proposal

    assessment.respond = lambda request: decision(0.01)
    result, episode = review(repository, assessment, Reviewer())
    record = proposal(result, repository=episode.repository, pr_number=episode.pr_number, review_id=episode.review_id, head_sha=episode.head_sha, base_sha=episode.base_sha, validation_snapshot=episode.validation_snapshot)
    payload = json.loads(record.result_payload)
    payload["verification_execution"]["episode"][identity] = "different"
    with pytest.raises(DeferredPRValidationStateError, match="verification episode"):
        replace(record, result_payload=json.dumps(payload)).restore_result()
    assert len(assessment.calls) == 1


def test_attempt_observation_failure_does_not_change_selection_budget_or_review(repository, assessment, monkeypatch):
    from auto_coder.review_capture import validation_evidence

    assessment.respond = lambda request: decision(0.01)
    writes = []

    def fail(self, receipt):
        writes.append(receipt)
        raise OSError("unavailable diagnostics")

    monkeypatch.setattr(validation_evidence.AttemptEvidenceRecorder, "observe_verification_execution", fail)
    recorder = validation_evidence.AttemptEvidenceRecorder(validation_evidence.AttemptIdentity(repository="owner/repo", pr_number=2982), validation_evidence.observe_controller_artifact())
    with validation_evidence.bind_recorder(recorder):
        result, state = review(repository, assessment, Reviewer())
    assert writes[0].episode.candidates[0].admission is None and writes[0].episode.execution_consumed
    assert writes[-1].episode.disposition == "recovered"
    assert state.evidence_accepted and result.is_pass and len(assessment.calls) == 1


@pytest.mark.parametrize("partial", [False, True])
def test_ordinary_semantic_checks_have_final_say_over_static_resolution(repository, assessment, partial):
    from auto_coder.adversarial_validator import _observation_identity

    assessment.respond = lambda request: decision(0.01)

    def final(resolution):
        observations = []
        if partial:
            scope = "public import"
            observations.append(
                {
                    "observation_id": _observation_identity(RID, scope),
                    "requirement_id": RID,
                    "scope": scope,
                    "scope_anchor": scope,
                    "outcome": "PARTIAL",
                    "evidence": "Read assignment to VALUE.",
                    "evidence_source": "sample_target/__init__.py",
                    "remaining_question": "Is the exported value replaced on import?",
                }
            )
        return _answer(verification_probe=None, probe_resolution=resolution, requirement_observations=observations, requirement_coverage=[{"requirement_id": RID, "status": "VERIFIED", "evidence": "Read VALUE = 42 in the admitted module."}])

    reviewer = Reviewer(final=final)
    result, state = review(repository, assessment, reviewer)
    assert reviewer.turns == ["recovery", "adjudication"] and len(assessment.calls) == 1
    assert result.is_pass is (not partial), (result.summary, result.diagnostic_reason)
    assert state.evidence_accepted is (not partial), state
    if partial:
        assert result.requirement_coverage[0].status == "UNVERIFIED"
        assert result.diagnostic_category == "unfinished_requirement_observations"


@pytest.mark.parametrize("path,approved", [("tests/test_answer.py", True), ("tests/README.md", False), ("src/contest.py", False)])
def test_explicit_committed_test_requires_a_committed_test_citation(repository, assessment, path, approved):
    root, subject = repository
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("from sample_target import VALUE\ndef test_answer():\n    assert VALUE == 42\n")
    _git(root, "add", path)
    assert git_commit_with_retry("Add admitted evidence fixture", cwd=str(root), allow_repair=False).success
    subject = replace(subject, head_sha=_git(root, "rev-parse", "HEAD"))
    assessment.respond = lambda request: decision(0.01)
    reviewer = Reviewer(final=lambda resolution: _answer(probe_resolution=resolution, requirement_coverage=[{"requirement_id": RID, "status": "VERIFIED", "evidence": f"Read VALUE = 42 and {path} contains assert VALUE == 42."}]))
    reviewer.committed_test = {"path": path, "line": 3, "quote": "assert VALUE == 42"}
    result, state = review((root, subject), assessment, reviewer, requirement_text="Committed regression tests are required.")
    assert result.is_pass is state.evidence_accepted is approved


@pytest.mark.parametrize("text", ["The change must not add committed regression tests.", "This behavior must work without committed tests."])
def test_negative_test_clause_does_not_create_a_new_deliverable(repository, assessment, text):
    assessment.respond = lambda request: decision(0.01)
    result, state = review(repository, assessment, Reviewer(), requirement_text=text)
    assert result.is_pass and state.evidence_accepted
