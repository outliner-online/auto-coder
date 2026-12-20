"""Ordinary recovery with a real controller, delegated launcher and adjudication."""

import json
from dataclasses import asdict, replace

import httpx
import pytest

from auto_coder import probe_input_runtime
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from auto_coder.probe_admission_metrics import probe_summary
from auto_coder.review_audit import ReviewAuditStore
from tests.probe_admission_support import probe_runtime, supported_probe  # noqa: F401
from tests.probe_profile import delegation  # noqa: F401
from tests.test_probe_admission_metrics import REPO, configure, retained_review, store  # noqa: F401
from tests.test_probe_recovery import SOURCE, Reviewer, counterexample, decision, review
from tests.test_verification_probes import _answer, _request, repository  # noqa: F401

pytestmark = pytest.mark.usefixtures("_use_real_commands")


@pytest.mark.parametrize("case", ["success", "counterexample", "no_evidence", "unadjudicated", "third"])
def test_replacement_requires_fresh_admission_and_exactly_one_real_launch(repository, supported_probe, monkeypatch, case):
    launches = []
    release = probe_input_runtime.PreparedInputs.release

    def count_launch(self, expected, *args, **kwargs):
        launches.append(expected)
        return release(self, expected, *args, **kwargs)

    monkeypatch.setattr(probe_input_runtime.PreparedInputs, "release", count_launch)
    supported_probe.respond = lambda request: decision(0.01 if len(supported_probe.calls) == 1 else 1.0)
    program = "from sample_target import VALUE\nprint('observed:', VALUE, flush=True)\n"
    final = None
    requirement = "Return the committed answer 42."
    if case == "counterexample":
        program += "raise SystemExit(7)\n"
        requirement = "Return the committed answer 43."
        final = counterexample
    elif case == "no_evidence":
        final = _answer()
    elif case == "unadjudicated":
        final = RuntimeError("interrupted")
    elif case == "third":
        final = _answer(_request("print('third')"))
    reviewer = Reviewer("probe", asdict(_request(program)), quote="observed: 42", final=final)
    result, episode = review(repository, supported_probe, reviewer, requirement_text=requirement)
    assert reviewer.turns == ["recovery", "adjudication"]
    assert len(supported_probe.calls) == len(episode.candidates) == 2
    assert len(launches) == 1 and episode.recovery_consumed and episode.execution_consumed
    assert episode.started and episode.completed and episode.returncode == (7 if case == "counterexample" else 0)
    original, replacement = episode.candidates
    first, second = original.admission, replacement.admission
    assert replacement.parent_id == original.candidate_id and replacement.candidate_id == episode.alternative_id
    assert first.classification == "DENY" and first.generated_started is first.preparation_started is False
    assert second.classification == "ALLOW" and second.generated_started and second.usable
    assert second.release_attempted and second.settled and second.limits_verified and second.inputs_verified
    assert first.assessment_id != second.assessment_id and first.source_digest != second.source_digest
    assert (launches[0].invocation, launches[0].source_digest) == (second.invocation_id, second.source_digest)
    assert first.invocation_id != second.invocation_id == result.verification_execution.invocation_id
    assert first.context_digest == second.context_digest and first.profile_digest == second.profile_digest
    inputs = [json.loads(call.content)["input"][0]["content"][0]["data"] for call in supported_probe.calls]
    assert [item["request"]["source"] for item in inputs] == [SOURCE, program]
    assert "observed: 42" in reviewer.prompts[-1] and SOURCE not in reviewer.prompts[-1]
    if case in {"success", "counterexample"}:
        assert episode.disposition == "recovered" and episode.evidence_accepted
        assert result.is_pass == (case == "success") and result.needs_fix == (case == "counterexample")
    else:
        assert not result.is_pass and not result.allows_auto_merge and not episode.evidence_accepted
        assert episode.disposition == ("unrecovered" if case == "no_evidence" else "unknown")
    encoded = serialize_ordinary_result(result)
    assert "FIRST_PROPOSAL_NEVER_LAUNCHED" not in encoded and "from sample_target import VALUE" not in encoded
    restored = deserialize_ordinary_result(encoded)
    assert restored.verification_execution.episode == episode and restored.is_pass == result.is_pass
    assert len(launches) == 1 and len(supported_probe.calls) == 2


class OriginalReviewer:
    def __init__(self):
        self.turns = []

    def __call__(self, session, prompt, **kwargs):
        self.turns.append("adjudication")
        return _answer()


def test_six_actual_submissions_separate_verification_loss_and_launch_failure(tmp_path, store, repository, supported_probe):
    """Exercise the AS-001 denominators including a nonzero replacement."""
    configure(tmp_path, supported_probe.settings)
    replies = iter((decision(1), decision(0.01), decision(1), decision(0.61), httpx.Response(503), decision(1)))
    supported_probe.respond = lambda request: next(replies)
    root, subject = repository

    def target(index):
        # Keep the failed implementation's correction obligations local
        # to its PR while exercising the repository-wide observation window.
        return root, replace(subject, pr_number=subject.pr_number + index)

    _, original = retained_review(target(0), supported_probe, OriginalReviewer(), request=_request("from sample_target import VALUE\nassert VALUE == 42\n"))
    assert original.disposition == "original" and original.started and original.completed and original.returncode == 0
    assert original.candidates[0].admission.usable is True

    alternative = _request("from sample_target import VALUE\nprint('Counterexample', VALUE, flush=True)\nassert VALUE == 43\n")
    reviewer = Reviewer("probe", asdict(alternative), quote="Counterexample 42", final=counterexample)
    result, recovered = retained_review(target(1), supported_probe, reviewer, requirement_text="Return the committed answer 43.")
    assert result.needs_fix and not result.allows_auto_merge
    first, replacement = recovered.candidates
    assert first.admission.classification == "DENY" and first.admission.generated_started is False
    assert replacement.admission.classification == "ALLOW" and replacement.admission.generated_started is True
    assert replacement.returncode == 1 and replacement.admission.usable
    assert recovered.disposition == "recovered" and recovered.evidence_accepted
    assert recovered.alternative_parent == first.candidate_id and recovered.alternative_id == replacement.candidate_id

    _, unresolved = retained_review(target(2), supported_probe, Reviewer(quote="Unobserved alternative"))
    assert unresolved.disposition == "unrecovered" and unresolved.candidates[0].admission.classification == "UNCERTAIN"
    _, interrupted = retained_review(target(3), supported_probe, Reviewer(final=RuntimeError("adjudication interrupted")))
    assert interrupted.disposition == "unknown" and interrupted.candidates[0].admission.classification == "ERROR"

    supported_probe.config.VERIFICATION_PROBE_CONFIGURATION = replace(supported_probe.settings, delegation=str(tmp_path / "undelegated"))
    _, unavailable = retained_review(target(4), supported_probe, Reviewer())
    assert unavailable.candidates[0].admission.classification == "ALLOW"
    assert unavailable.candidates[0].started is False
    metrics = probe_summary(store, REPO)
    assert metrics.reviews == 5 and metrics.dispositions["unknown"] == 1 and metrics.partial == 0
    assert metrics.observed.gates == {"ALLOW": 3, "DENY": 1, "UNCERTAIN": 1, "ERROR": 1}
    assert metrics.observed.reasons == {"policy": 1, "uncertain": 1, "transport": 1}
    assert metrics.observed.execution_unavailable == 1
    assert (metrics.observed.recovered, metrics.observed.unrecovered) == (1, 1)
    assert metrics.observed.scores["ordinary"][-1] == 1
    assert metrics == probe_summary(ReviewAuditStore(), REPO)
    assert len(supported_probe.calls) == 6
