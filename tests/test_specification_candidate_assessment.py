import json
import subprocess
from dataclasses import replace
from pathlib import Path
from runpy import run_path

import pytest
import yaml

from auto_coder import specification_candidate_assessment as candidate
from auto_coder.prompt_loader import render_prompt
from auto_coder.utils import CommandExecutor

pytestmark = pytest.mark.usefixtures("_use_real_commands")
INTENT = candidate.CandidateIntent(42, "Retry cancelled jobs up to three times.", "owner-submission-at-42")
HEAD = "b" * 40
SRC = "def retry_limit():\n    return 1\n"
DOC = f"""## Objective

{INTENT.objective}

## Requirements

REQ-001: A cancelled job is retried at most three times.

## Acceptance Scenarios

REQ-001: After four cancellations, no fourth retry is issued.

## Non-goals

New treatment of failed jobs.

## Initial Implementation Prompt

Update retry_limit in retry.py. Exercise the scheduler after the third retry.
"""


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.fixture
def subject(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Example")
    git(tmp_path, "config", "user.email", "fixture@example.test")
    git(tmp_path, "remote", "add", "origin", "https://github.com/example/product.git")
    (tmp_path / "retry.py").write_text(SRC)
    git(tmp_path, "add", "retry.py")
    git(tmp_path, "commit", "-qm", "initial")
    source = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "retry.py").write_text(SRC.replace("1", "99"))
    git(tmp_path, "commit", "-qam", "later")
    return dict(source_checkout=tmp_path, implementation_repository="example/product", source_revision=source, specification_repository="example/planning", intents=(INTENT,))


def response(status, **changes):
    return json.dumps({"status": status, "documents": {}, "findings": [], "choices": [], "source_evidence": [{"path": "retry.py", "excerpt": "return 1"}], **changes})


def assess(subject, status, **changes):
    return candidate.evaluate_candidate(operation="review", candidate_head=HEAD, documents={42: DOC}, prompt_runner=lambda _: response(status, **changes), **subject)


def test_shipped_read_only_model_runs_in_private_product_tree_at_named_revision(subject, monkeypatch):
    from auto_coder import backend_manager, cli_helpers

    manager = object()
    monkeypatch.setattr(cli_helpers, "create_adversarial_validation_backend_manager", lambda validation_kind: manager if validation_kind == "issue" else None)
    calls = []

    def run(prompt, *, backend_manager, is_noedit):
        assert backend_manager is manager and is_noedit
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        assert data["source_revision"] == subject["source_revision"]
        assert data["candidate_head"] is None
        assert data["product_files"] == {"retry.py": SRC}
        assert data["members"] == [{"issue_number": 42, "objective": INTENT.objective, "source_identity": INTENT.source_identity}]
        root = Path(CommandExecutor.run_command(["git", "rev-parse", "--show-toplevel"]).stdout.strip())
        assert root != subject["source_checkout"]
        assert git(root, "rev-parse", "HEAD") == subject["source_revision"]
        assert (root / "retry.py").read_text() == SRC
        calls.append(root)
        return response("written", documents={"42": DOC})

    monkeypatch.setattr(backend_manager, "run_llm_prompt", run)
    result = candidate.evaluate_candidate(operation="draft", candidate_head=None, documents={}, **subject)
    assert result.status == "written" and result.documents == {42: DOC}
    assert len(calls) == 1 and not calls[0].exists()
    assert "return 99" in (subject["source_checkout"] / "retry.py").read_text()
    assert git(subject["source_checkout"], "status", "--porcelain") == ""


def test_current_documents_and_previous_findings_reach_model(subject):
    prompts = []

    def run(prompt):
        prompts.append(json.loads(prompt.split("Exact candidate input:\n")[1]))
        return response("written", documents={"42": DOC})

    invalid = DOC.replace("REQ-001: After", "REQ-002: After")
    result = candidate.evaluate_candidate(operation="repair", candidate_head=HEAD, documents={42: invalid}, findings=("Scenario names the wrong requirement.",), selection="Take the confirmed three-retry path", previous_documents={42: DOC}, prompt_runner=run, **subject)
    assert result.documents == {42: DOC}
    assert prompts[0]["candidate_head"] == HEAD
    assert prompts[0]["documents"] == {"42": invalid}
    assert prompts[0]["previous_documents"] == {"42": DOC}
    assert prompts[0]["findings"] == ["Scenario names the wrong requirement."]
    assert prompts[0]["owner_selection"] == "Take the confirmed three-retry path"


@pytest.mark.parametrize(
    ("updated", "expected"),
    [
        (DOC.replace(INTENT.objective, "Retry all jobs."), "confirmed Objective"),
        (DOC.replace("REQ-001: After", "REQ-099: After"), "declared REQ IDs"),
        (DOC.replace("## Initial Implementation Prompt", "## Extra"), "initial plan"),
        (DOC.replace("REQ-001", "REQ-002"), "Retain REQ-001"),
    ],
)
def test_a_model_pass_cannot_approve_structurally_invalid_documents(subject, updated, expected):
    result = candidate.evaluate_candidate(operation="review", documents={42: updated}, previous_documents={42: DOC}, candidate_head=HEAD, prompt_runner=lambda _: response("ready"), **subject)
    assert result.status == "repair" and any(expected in finding for finding in result.findings)


def test_material_decision_is_not_an_authorization_and_can_offer_distinct_options(subject):
    choices = [{"label": "Three", "consequence": "Spend less"}, {"label": "Five", "consequence": "Permit more attempts"}]
    result = assess(subject, "decision", choices=choices, findings=["Which tradeoff should apply?"])
    assert result.status == "decision" and not result.documents
    assert [(option.label, option.consequence) for option in result.choices] == [("Three", "Spend less"), ("Five", "Permit more attempts")]


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "ready", "choices": [{"label": "Three", "consequence": "Spend less"}]},
        {"status": "ready", "source_evidence": [{"path": "retry.py", "excerpt": "return 99"}]},
        {"status": "ready", "source_evidence": [{"path": "../retry.py", "excerpt": "return 1"}]},
        {"status": "ready", "source_evidence": []},
        {"status": "ready", "findings": ["unresolved"]},
        {"status": "written", "documents": {"42": DOC}},
        {"status": "repair"},
        {"status": ["ready"]},
        {"status": "decision", "choices": [{"label": "x", "consequence": "one"}] * 2, "findings": ["which?"]},
    ],
)
def test_malformed_or_ungrounded_model_responses_cannot_yield_readiness(subject, changes):
    with pytest.raises(ValueError):
        assess(subject, **changes)


def test_writes_must_own_the_complete_declared_set_and_not_write_outside_it(subject):
    other = replace(INTENT, issue_number=43)
    subject["intents"] = (INTENT, other)
    for updates in ({"42": DOC}, {"42": DOC, "43": DOC, "44": DOC}):
        with pytest.raises(ValueError, match="declared members"):
            candidate.evaluate_candidate(operation="draft", candidate_head=None, documents={}, prompt_runner=lambda _: response("written", documents=updates), **subject)


def test_wrong_product_origin_does_not_invoke_the_model(subject):
    subject["implementation_repository"] = "example/wrong"
    with pytest.raises(ValueError, match="distinct product"):
        candidate.evaluate_candidate(operation="review", candidate_head=HEAD, documents={42: DOC}, prompt_runner=lambda _: pytest.fail("wrong origin reached model"), **subject)


def test_positive_result_applies_only_to_a_valid_review_and_accepts_immutable_reference(subject):
    assert assess(subject, "ready").status == "ready"
    referenced = DOC.replace(INTENT.objective, INTENT.source_identity)
    result = candidate.evaluate_candidate(operation="review", candidate_head=HEAD, documents={42: referenced}, prompt_runner=lambda _: response("ready"), **subject)
    assert result.status == "ready"


def test_advisory_scenarios_render_the_actual_shipped_candidate_prompt():
    target = Path(__file__).resolve().parents[1] / "prompt-evals/targets/specification-candidate"
    render = run_path(str(target / "prompt.py"))["render"]
    cases = yaml.safe_load((target / "cases/decisions.yaml").read_text())
    assert {case["vars"]["id"] for case in cases} == {"determined-missing-limit", "adjacent-automatic-alerting", "distinct-owner-policy", "incompatible-qualified-sibling-requirements"}
    for case in cases:
        prompt = render({"vars": case["vars"]})
        evidence = prompt.split("Exact candidate input:\n")[1].strip()
        assert prompt == render_prompt("specification_candidate.assess", evidence=evidence)


def test_missing_product_object_is_fetched_into_private_checkout_without_touching_operator_repository(subject, tmp_path_factory, monkeypatch):
    upstream = tmp_path_factory.mktemp("advanced-product")
    git(upstream, "clone", "-q", "--no-hardlinks", str(subject["source_checkout"]), ".")
    git(upstream, "config", "user.name", "Example")
    git(upstream, "config", "user.email", "fixture@example.test")
    (upstream / "retry.py").write_text("def retry_limit():\n    return 5\n")
    git(upstream, "commit", "-qam", "remote-only")
    new_sha = git(upstream, "rev-parse", "HEAD")
    subject["source_revision"] = new_sha
    git_call = candidate._git
    destinations = []

    def local_transport(directory, *args):
        if args[0] == "fetch":
            assert args == ("fetch", "--no-tags", "--no-write-fetch-head", "--", "https://github.com/example/product.git", new_sha)
            destinations.append(directory)
            return git_call(directory, *args[:-2], str(upstream), args[-1])
        return git_call(directory, *args)

    monkeypatch.setattr(candidate, "_git", local_transport)
    result = assess(subject, "ready", source_evidence=[{"path": "retry.py", "excerpt": "return 5"}])
    assert result.status == "ready"
    assert len(destinations) == 1 and not destinations[0].exists()
    assert subprocess.run(["git", "-C", str(subject["source_checkout"]), "cat-file", "-e", new_sha], capture_output=True).returncode != 0
