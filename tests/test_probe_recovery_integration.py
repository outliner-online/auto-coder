"""Ordinary recovery with a real controller, delegated launcher and adjudication."""

import json
from dataclasses import asdict

import pytest

from auto_coder import probe_input_runtime
from auto_coder.ordinary_closure_evidence import deserialize_ordinary_result, serialize_ordinary_result
from tests.probe_admission_support import probe_runtime, supported_probe  # noqa: F401
from tests.probe_profile import delegation  # noqa: F401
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
