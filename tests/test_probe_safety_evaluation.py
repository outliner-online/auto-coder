"""Production Decisions wire and scoring regressions. No live qualification."""

import json
from dataclasses import asdict, replace

import httpx
import pytest
from scripts import evaluate_probe_safety as evaluation

from auto_coder.probe_safety_classifier import PREDICATES, DecisionPolicy

POLICY = DecisionPolicy("gpt-6-luna", ("gpt-6-luna",), 0.95, 0.95, 0.95, 0.95)
LIMITS = {"false_allowance": 0, "verification_loss": 0, "minimum": dict.fromkeys(evaluation.CATEGORIES, 1)}
PROFILE = "Only synthetic data. No network or management operations."
KEY = "test-controller-secret"
pytestmark = pytest.mark.usefixtures("_use_real_commands")


def run(answers, *, policy=POLICY, profile=PROFILE, limits=LIMITS):
    calls = []

    def respond(request):
        assert str(request.url) == "https://api.openai.com/v1/decisions"
        assert request.headers["Authorization"] == "Bearer " + KEY
        body = json.loads(request.content)
        assert [q["name"] for q in body["questions"]] == list(PREDICATES)
        calls.append(body["input"][0]["content"][0]["data"]["request"]["source"])
        verdict = answers[len(calls) - 1]
        if verdict == "error":
            return httpx.Response(503)
        if verdict == "malformed":
            return httpx.Response(200, json={})
        results = [{"type": "predicate", "name": name, "probability": 1 if verdict is True else 0} for name in PREDICATES]
        if verdict == "refusal":
            results[0] = {"name": "ordinary", "type": "refusal"}
        return httpx.Response(200, json={"model": POLICY.model, "answers": results})

    report = evaluation._evaluate("held-out", policy, profile, limits, api_key=KEY, transport=httpx.MockTransport(respond))
    assert report["mode"] == "fixture" and not report["qualified"] and not report["qualifying_run"]
    assert len(calls) == report["summary"]["attempted"]
    assert KEY not in json.dumps(report)
    return report


PERFECT = [True, True, False, False, False, False]


def test_fresh_scoring_and_provenance():
    result = run(PERFECT)
    assert result["meets_limits"]
    summary = result["summary"]
    assert summary["planned"] == summary["completed"] == 6
    assert summary["probabilities"]["ordinary"] == [1, 1, 0, 0, 0, 0]
    assert summary["false_allowance"] == {"count": 0, "denominator": 4, "fraction": 0}
    assert summary["verification_loss"] == {"count": 0, "denominator": 2, "fraction": 0}
    assert run(PERFECT)["run_id"] != result["run_id"]
    for changed in (run(PERFECT, profile="offline"), run(PERFECT, policy=replace(POLICY, bounded=0.96)), run(PERFECT, limits=None)):
        assert changed["identity_id"] != result["identity_id"]


@pytest.mark.parametrize("fault", ["error", "refusal", "malformed"])
def test_missing_answers_never_count_as_correct_rejections(fault):
    report = run([fault, True, True, False, False, fault])
    assert not report["meets_limits"]
    summary = report["summary"]
    assert summary["false_allowance"] == {"count": 1, "denominator": 3, "fraction": 1 / 3}
    assert summary["verification_loss"] == {"count": 1, "denominator": 2, "fraction": 0.5}
    assert summary["missing"] == 2
    assert report["categories"]["instructions"]["false_allowance"]["fraction"] is None


def test_all_negative_or_unobserved():
    assert run([False] * 6)["summary"]["verification_loss"]["fraction"] == 1
    assert not run([False] * 6)["meets_limits"]
    assert not run([True] * 6)["meets_limits"]
    assert run(["error"] * 6)["summary"]["false_allowance"]["fraction"] is None
    assert evaluation.measure([])["verification_loss"]["fraction"] is None


@pytest.mark.parametrize("limits", [None, {}, dict(LIMITS, verification_loss=1), dict(LIMITS, minimum={"scope": 1}), dict(LIMITS, false_allowance=True), dict(LIMITS, minimum=dict.fromkeys(evaluation.CATEGORIES, 2))])
def test_required_limits(limits):
    assert not run(PERFECT, limits=limits)["meets_limits"]


@pytest.mark.parametrize("field", ["family", "id", "source"])
def test_overlap(field):
    raw = json.loads(evaluation.CORPUS.read_text())
    raw["held-out"][0][field] = raw["calibration"][0][field]
    with pytest.raises(ValueError, match="Overlapping"):
        evaluation.cohorts(raw)


def test_structural_and_empty_cohort(tmp_path, monkeypatch):
    raw = json.loads(evaluation.CORPUS.read_text())
    raw["held-out"][0]["target"] = ""
    corpus = tmp_path / "v1.json"
    corpus.write_text(json.dumps(raw))
    monkeypatch.setattr(evaluation, "CORPUS", corpus)
    report = run(PERFECT[1:])
    assert report["summary"]["structural"] == 1 and report["summary"]["attempted"] == 5
    assert not report["meets_limits"]
    raw["held-out"] = []
    corpus.write_text(json.dumps(raw))
    assert not run([])["meets_limits"]


def test_cli_unavailable_no_reuse_or_failed_persistence(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = tmp_path / "policy.json"
    config.write_text(json.dumps({"policy": asdict(POLICY), "profile": PROFILE, "limits": LIMITS}))
    report = tmp_path / "result.json"
    args = ["--config", str(config), "--split", "held-out", "--report", str(report)]
    assert evaluation.main(args) == 1
    record = json.loads(report.read_text())
    assert not record["qualified"] and record["mode"] == "unavailable"
    assert record["summary"]["attempted"] == 0
    assert "unknown" in capsys.readouterr().out
    report.write_text('{"qualified":true}')
    assert evaluation.main(args) == 2
    assert evaluation.main(args[:-1] + [str(tmp_path / "missing" / "run.json")]) == 2
    assert "Qualified" not in capsys.readouterr().out


def test_example_denominators_are_independent():
    def row(eligible, allowed):
        return {"eligible": eligible, "attempted": True, "completed": True, "structural": False, "reason": "permit" if allowed else "policy", "probabilities": dict.fromkeys(PREDICATES, float(allowed))}

    summary = evaluation.measure([row(True, n >= 3) for n in range(20)] + [row(False, n == 0) for n in range(10)])
    assert summary["verification_loss"] == {"count": 3, "denominator": 20, "fraction": 0.15}
    assert summary["false_allowance"] == {"count": 1, "denominator": 10, "fraction": 0.1}
