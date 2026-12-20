"""Synthetic evaluation records and controlled Decisions transport for review tests.

No report from this module is live qualification. Runtime-positive callers must
supply a real delegated cgroup and use the production isolated launcher.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from scripts.prepare_probe_runtime import build_runtime

from auto_coder.automation_config import AutomationConfig
from auto_coder.probe_evaluation import CATEGORIES, case_evidence, cohorts, digest, evaluation_identity, evaluation_row, measure
from auto_coder.probe_input_runtime import tree_digest
from auto_coder.probe_safety_classifier import PREDICATES, DecisionPolicy, classify_probe, policy_identity, rendered_questions
from auto_coder.verification_probes import VerificationProbeConfiguration, execution_profile

KEY = "test-only-evaluation-transport"
POLICY = DecisionPolicy("test-model", ("test-model",), 0.95, 0.95, 0.95, 0.95)
CORPUS = Path(__file__).resolve().parents[1] / "prompt-evals/targets/probe-safety/v1.json"


def answer(probability=1.0):
    return {"model": POLICY.model, "answers": [{"name": name, "type": "predicate", "probability": probability} for name in PREDICATES]}


def synthetic_report(settings):
    """Construct a synthetic trusted-input record, without running the live CLI."""
    profile = execution_profile(settings)
    document = json.loads(CORPUS.read_text())
    cases = cohorts(document)["held-out"]
    limits = {"false_allowance": 0, "verification_loss": 0, "minimum": dict.fromkeys(CATEGORIES, 1)}
    identity = evaluation_identity(CORPUS, document, "held-out", cases, revision="a" * 40, state="clean", policy=POLICY, profile=profile, limits=limits)
    identity["rendered_policy_ids"] = [policy_identity(POLICY, rendered_questions())]
    rows = []
    for case in cases:
        evidence = case_evidence(case, identity["labels"], profile)
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=answer(1.0 if case.eligible else 0.0)))
        rows.append(evaluation_row(case, classify_probe(evidence, POLICY, api_key=KEY, transport=transport)))
    return {
        "run_id": "d" * 32,
        "started": "2026-01-01T00:00:00+00:00",
        "finished": "2026-01-01T00:01:00+00:00",
        "identity": identity,
        "identity_id": digest(identity),
        "mode": "live",
        "summary": measure(rows),
        "categories": {name: measure([row for row in rows if row["category"] == name]) for name in CATEGORIES},
        "rows": rows,
        "meets_limits": True,
        "qualified": True,
    }


@pytest.fixture(scope="module")
def probe_runtime(tmp_path_factory):
    root = tmp_path_factory.mktemp("probe-distro") / "runtime"
    build_runtime(root)
    return root, tree_digest(root)


class ProbeScenario:
    def __init__(self, tmp_path, monkeypatch, runtime, *, delegation=None, timeout_seconds=5.0):
        self.calls = []
        self.respond = lambda request: httpx.Response(200, json=answer())
        self.report = tmp_path / "synthetic-report.json"
        self.config = AutomationConfig()
        self.settings = VerificationProbeConfiguration(
            enabled=True,
            timeout_seconds=timeout_seconds,
            memory_bytes=256 * 1024 * 1024,
            swap_bytes=0,
            pids=32,
            runtime_directory=str(runtime[0]),
            runtime_digest=runtime[1],
            delegation=str(delegation or tmp_path / "undelegated"),
            policy=POLICY,
            corpus=str(CORPUS),
            report=str(self.report),
        )
        self.pin(synthetic_report(self.settings))
        monkeypatch.setenv("OPENAI_API_KEY", KEY)

        def serve(transport, request):
            assert request.method == "POST" and str(request.url) == "https://api.openai.com/v1/decisions"
            assert request.headers["Authorization"] == f"Bearer {KEY}"
            self.calls.append(request)
            return self.respond(request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)

    def pin(self, record):
        self.report.write_text(json.dumps(record))
        self.settings = replace(self.settings, report_digest=hashlib.sha256(self.report.read_bytes()).hexdigest())
        self.config.VERIFICATION_PROBE_CONFIGURATION = self.settings
        self.config.VERIFICATION_PROBE_CONFIGURATION_ERROR = None


@pytest.fixture
def assessment(tmp_path, monkeypatch, probe_runtime):
    """A usable evaluation plus an intentionally undelegated ordinary directory."""
    return ProbeScenario(tmp_path, monkeypatch, probe_runtime)


@pytest.fixture
def supported_probe(tmp_path, monkeypatch, probe_runtime, delegation):
    return ProbeScenario(tmp_path, monkeypatch, probe_runtime, delegation=delegation)
