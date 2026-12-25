"""Run writable review experiments through the PR processor against a real Git remote."""

from __future__ import annotations

import json
import runpy
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable
from unittest.mock import Mock

import pytest

from auto_coder import pr_processor
from auto_coder.automation_config import ProcessedPRResult, PRProcessingOutcome
from auto_coder.cli_helpers import AdversarialValidationAvailability
from auto_coder.execution_trace import get_trace_collector
from auto_coder.github_app_reviewer import ReviewPublicationResult
from auto_coder.pr_automation_guard import PRCommit, PRCommitHistory
from auto_coder.reviewer_session_registry import ReviewerSession, ReviewerSessionRegistry
from auto_coder.utils import CommandExecutor
from tests.test_pr_adversarial_review_audit import (  # noqa: F401 (audit_store is a shared fixture)
    PASS_PAYLOAD,
    PR_NUMBER,
    REPO_NAME,
    MockReviewerClient,
    _apply_standard_merge_gates,
    _build_backend_manager,
    _build_config,
    _build_github_client,
    _build_pr_data,
    _build_pr_repo,
    _git,
    audit_store,
)


@dataclass
class ReviewFlow:
    repository: Path
    remote: Path
    initial_head: str
    base: str
    client: object
    config: object
    reviewer: MockReviewerClient
    publication: Mock
    merge: Mock
    seen: list[tuple[str, str, Path]] = field(default_factory=list)
    last_status: ProcessedPRResult | None = None

    def head(self) -> str:
        return _git(["rev-parse", "refs/heads/feature-branch"], self.remote)

    def metadata(self) -> dict:
        metadata = _build_pr_data(self.head(), base_sha=self.base)
        metadata["head"]["repo"] = {"full_name": REPO_NAME}
        return metadata

    def history(self, repository: str, pr_number: int) -> PRCommitHistory:
        assert (repository, pr_number) == (REPO_NAME, PR_NUMBER)
        head = self.head()
        shas = _git(["rev-list", "--reverse", f"{self.base}..{head}"], self.remote).splitlines()
        commits = tuple(PRCommit(sha, _git(["show", "-s", "--format=%B", sha], self.remote)) for sha in shas)
        return PRCommitHistory(head, len(commits), commits)

    def run(self):
        # GitHub exposes the updated branch through this ref after a push.
        _git(["update-ref", f"refs/pull/{PR_NUMBER}/head", self.head()], self.remote)
        metadata = self.metadata()
        self.last_status = ProcessedPRResult(metadata)
        with get_trace_collector().start_execution(REPO_NAME, "pr", PR_NUMBER, origin="worker"):
            return pr_processor._handle_pr_merge(self.client, REPO_NAME, metadata, self.config, {}, self.last_status)


def _caller_snapshot(repository: Path) -> tuple:
    return (
        _git(["rev-parse", "HEAD"], repository),
        _git(["symbolic-ref", "HEAD"], repository),
        _git(["status", "--porcelain"], repository),
        _git(["diff", "--binary"], repository),
        _git(["diff", "--cached", "--binary"], repository),
        (repository / "untracked.txt").read_bytes(),
    )


def _ordinary_finding_payload() -> str:
    payload = json.loads(PASS_PAYLOAD)
    payload.update(
        result="NEEDS_FIX",
        summary="The admitted HEAD returns incorrect. The local correction now returns hello; it still needs independent review.",
        requirement_coverage=[{"requirement_id": "#99/REQ-001", "status": "VIOLATED", "evidence": "At the admitted HEAD, sample.greet() returns incorrect instead of hello."}],
        findings=[
            {
                "finding_identity": "incorrect-greeting",
                "correction_identity": "restore-required-greeting",
                "requirement_ids": ["#99/REQ-001"],
                "violated_requirement": "greet() returns the string hello.",
                "evidence_classification": "DEMONSTRATED",
                "reachability": "Import sample and call greet() at the admitted input HEAD.",
                "required_behavior": "greet() returns the string hello.",
                "actual_behavior": "greet() returns the string incorrect.",
                "evidence": "sample.py:2 at the admitted HEAD returns incorrect; the pre-edit call confirms this value.",
                "counterexample": "Calling greet() at the admitted HEAD must return hello but returns incorrect.",
                "test_gap": "The admitted repository has no greeting regression test.",
                "suggested_regression_scenario": "Import sample and assert greet() == 'hello'.",
                "anchor_path": "sample.py",
                "anchor_line": 2,
                "anchor_side": "RIGHT",
            }
        ],
    )
    return json.dumps(payload)


def _strong_response_identity(prompt: str) -> dict:
    identity_block = prompt.split("Identity (copy every value exactly into the JSON response):\n", 1)[1].split("Issue identities:", 1)[0]
    payload = {}
    for line in identity_block.splitlines():
        key, separator, value = line.strip().partition("=")
        if separator:
            payload[key] = int(value) if key == "finding_set_revision" else value
    return payload


def _strong_finding_response(prompt: str) -> str:
    payload = _strong_response_identity(prompt)
    payload.update(
        result="FINDINGS",
        summary="The admitted HEAD returns incorrect. The local correction returns hello but requires independent review.",
        findings=[
            {
                "finding_id": "incorrect-greeting",
                "requirement_ids": ["#99/REQ-001"],
                "requirement_texts": ["REQ-001: greet() returns the string hello."],
                "counterexample": "Calling greet() at the admitted HEAD must return hello but returns incorrect.",
                "expected_behavior": "greet() returns hello.",
                "actual_behavior": "greet() returns incorrect.",
                "evidence": "sample.py:2 at the admitted HEAD returns incorrect; the pre-edit call confirms this value.",
                "affected_boundary": "sample.py:greet",
                "material_consequence": "The public greeting result violates the explicit required value.",
                "focused_regression_scenario": "Import sample and assert greet() == 'hello'.",
                "is_regression_gap": False,
            }
        ],
    )
    return json.dumps(payload)


def _edit_source(root: Path) -> None:
    source = root / "sample.py"
    assert runpy.run_path(str(source))["greet"]() == "incorrect"
    source.write_text('def greet():\n    return "hello"\n', encoding="utf-8")
    assert runpy.run_path(str(source))["greet"]() == "hello"


def _optional_source_edit(root: Path) -> None:
    source = root / "sample.py"
    assert runpy.run_path(str(source))["greet"]() == "hello"
    source.write_text(source.read_text() + "\n# Optional greeting explanation.\n", encoding="utf-8")


def _write_runtime_outputs(root: Path) -> None:
    for directory in (".agent-tmp", ".pytest_cache", "test-results"):
        output = root / directory / "review-output.txt"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("runtime evidence\n", encoding="utf-8")


@pytest.fixture
def flow(tmp_path, monkeypatch, _use_real_commands, audit_store, request):
    repository, head = _build_pr_repo(tmp_path)
    scenario_kind = getattr(request, "param", "")
    if scenario_kind == "defective":
        (repository / "sample.py").write_text('def greet():\n    return "incorrect"\n', encoding="utf-8")
        _git(["add", "sample.py"], repository)
        _git(["commit", "--amend", "--no-edit"], repository)
        head = _git(["rev-parse", "HEAD"], repository)
    if scenario_kind in {"dynamic", "interrupted-dynamic"}:
        (repository / "tests").mkdir()
        (repository / "tests" / "test_sample.py").write_text("def test_greeting():\n    assert True\n", encoding="utf-8")
        (repository / "scripts").mkdir()
        script = "#!/bin/bash\nset -e\nprintf '\\n# Source changed during dynamic verification.\\n' >> sample.py\n"
        if request.param == "interrupted-dynamic":
            script += "kill -TERM $$\n"
        (repository / "scripts" / "test.sh").write_text(script, encoding="utf-8")
        _git(["add", "tests", "scripts"], repository)
        _git(["commit", "-m", "add focused dynamic verification"], repository)
        head = _git(["rev-parse", "HEAD"], repository)
    base = _git(["rev-parse", f"{head}^"], repository)
    remote = tmp_path / "remote.git"
    _git(["clone", "--bare", str(repository), str(remote)], tmp_path)
    _git(["update-ref", "refs/heads/feature-branch", head], remote)
    _git(["update-ref", f"refs/pull/{PR_NUMBER}/head", head], remote)
    _git(["remote", "set-url", "origin", "https://github.com/owner/repo.git"], repository)
    _git(["config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git"], repository)
    monkeypatch.setenv("AUTO_CODER_WORKSPACE_ROOT", str(repository))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    _apply_standard_merge_gates(monkeypatch, merge_result=True)
    merge = Mock(return_value=True)
    publication = Mock(side_effect=lambda *args, **kwargs: ReviewPublicationResult(True, {"PASS": "APPROVE", "NEEDS_FIX": "REQUEST_CHANGES", "NEEDS_TESTS": "REQUEST_CHANGES"}.get(args[3].result, "COMMENT"), ""))
    monkeypatch.setattr(pr_processor, "_merge_pr", merge)
    monkeypatch.setattr(pr_processor, "publish_adversarial_review", publication)
    client = _build_github_client(head, repo=repository, base_sha=base)
    config = _build_config()
    seen: list[tuple[str, str, Path]] = []

    class Reviewer(MockReviewerClient):
        mutation: Callable[[Path], None] | None = None
        response_factory: Callable[[str], str] | None = None
        fail_after_edit = False

        def _response(self, mode: str, is_noedit: bool, prompt: str) -> str:
            assert is_noedit is False
            root = Path(CommandExecutor.run_command(["git", "rev-parse", "--show-toplevel"]).stdout.strip())
            examined = _git(["rev-parse", "HEAD"], root)
            seen.append((mode, examined, root))
            assert root != repository
            if self.mutation is not None:
                mutation, self.mutation = self.mutation, None
                mutation(root)
            if self.fail_after_edit:
                raise RuntimeError("reviewer interrupted before returning a result")
            self.calls.append(mode)
            return self.response_factory(prompt) if self.response_factory is not None else self._next()

        def _run_llm_cli(self, prompt, is_noedit=False):
            return self._response("fresh", is_noedit, prompt)

        def continue_session(self, session_id, prompt, is_noedit=False):
            return self._response("continue", is_noedit, prompt)

    first_response = _ordinary_finding_payload() if scenario_kind == "defective" else PASS_PAYLOAD
    reviewer = Reviewer("reviewer", responses=[first_response, PASS_PAYLOAD], session_id="review-provider-session")
    manager = _build_backend_manager(monkeypatch, {"reviewer": reviewer}, "reviewer")
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda validation_kind=None, execution_cwd=None: AdversarialValidationAvailability(backend_manager=manager))
    scenario = ReviewFlow(repository, remote, head, base, client, config, reviewer, publication, merge, seen)
    client.get_pull_request.side_effect = lambda *_args, **_kwargs: scenario.metadata()
    client.get_pull_request_metadata_strict.side_effect = lambda *_args, **_kwargs: scenario.metadata()
    client.get_pull_request_head_sha_strict.side_effect = lambda *_args, **_kwargs: scenario.head()
    client.get_pr_automation_history_strict.side_effect = scenario.history
    client.get_pr_diff.side_effect = lambda *_args, **_kwargs: _git(["diff", "--binary", base, scenario.head()], repository)

    (repository / "sample.py").write_text("staged caller changes\n", encoding="utf-8")
    _git(["add", "sample.py"], repository)
    (repository / "sample.py").write_text("unstaged caller changes\n", encoding="utf-8")
    (repository / "untracked.txt").write_text("preserved caller content\n", encoding="utf-8")
    return scenario


@pytest.fixture
def no_source_publication(monkeypatch):
    from auto_coder import local_review_repair

    commit = Mock(wraps=local_review_repair.git_commit_with_retry)
    push = Mock(wraps=local_review_repair.git_push)
    monkeypatch.setattr(local_review_repair, "git_commit_with_retry", commit)
    monkeypatch.setattr(local_review_repair, "git_push", push)
    yield
    commit.assert_not_called()
    push.assert_not_called()


@pytest.mark.parametrize("flow", ["defective"], indirect=True)
def test_ordinary_reviewer_can_try_fix_and_report_original_failure(flow, no_source_publication, monkeypatch):
    runtime_binding = Mock(wraps=pr_processor.bind_review_test_workspace)
    monkeypatch.setattr(pr_processor, "bind_review_test_workspace", runtime_binding)
    registry = ReviewerSessionRegistry()
    from tests import test_pr_adversarial_review_audit as audit

    adoption = audit._audit_specifications.resolve(flow.client, REPO_NAME, {"number": PR_NUMBER}).managed_contract.adoption
    retained = ReviewerSession(REPO_NAME, PR_NUMBER, "reviewer", "codex-cloud", "reviewer-model", "prior-review-session", flow.initial_head, adopted_specification_id=adoption.adoption_id)
    registry.save(retained)
    before = _caller_snapshot(flow.repository)
    flow.reviewer.mutation = _edit_source

    actions = flow.run()

    runtime_binding.assert_called_once_with(REPO_NAME, "ordinary", editable=True)
    assert flow.head() == flow.initial_head, actions
    assert 'return "incorrect"' in _git(["show", f"{flow.head()}:sample.py"], flow.remote)
    assert flow.reviewer.calls == ["continue"]
    flow.publication.assert_called_once()
    assert flow.publication.call_args.args[:3] == (REPO_NAME, PR_NUMBER, flow.initial_head)
    report = flow.publication.call_args.args[3]
    assert report.result == "NEEDS_FIX"
    assert [finding.finding_identity for finding in report.findings] == ["incorrect-greeting"]
    flow.merge.assert_not_called()
    assert _caller_snapshot(flow.repository) == before
    assert all(not root.exists() for _, _, root in flow.seen)
    retired = registry.get(REPO_NAME, PR_NUMBER, "reviewer", "codex-cloud", "reviewer-model")
    assert retired is not None and retired.session_id == ""


@pytest.mark.parametrize("flow", ["defective"], indirect=True)
def test_changed_requirement_invalidates_experimental_finding(flow, no_source_publication):
    def change_requirement(root):
        _edit_source(root)
        from tests import test_pr_adversarial_review_audit as audit

        audit._audit_specifications.adopt(REPO_NAME, PR_NUMBER, audit.ISSUE_NUMBER, audit.VALID_ISSUE_BODY.replace("string hello.", "string goodbye."))

    flow.reviewer.mutation = change_requirement
    flow.run()
    assert flow.head() == flow.initial_head
    assert flow.publication.call_args.args[3].result == "INCONCLUSIVE"
    flow.merge.assert_not_called()


@pytest.mark.parametrize("editing_verdict", ["PASS", "INCONCLUSIVE", "malformed"])
def test_optional_source_edits_cannot_approve_original(flow, no_source_publication, editing_verdict):
    before = _caller_snapshot(flow.repository)
    flow.reviewer.mutation = _optional_source_edit
    if editing_verdict == "malformed":
        response = "completed an optional source cleanup without valid review JSON"
    else:
        payload = json.loads(PASS_PAYLOAD)
        payload["result"] = editing_verdict
        if editing_verdict == "INCONCLUSIVE":
            payload["summary"] = "Decision-critical review evidence is unavailable."
            payload["requirement_coverage"][0].update(status="UNVERIFIED", evidence="The reviewer did not establish the required greeting result.")
        response = json.dumps(payload)
    flow.reviewer._responses = [response]

    flow.run()

    assert flow.head() == flow.initial_head
    assert "Optional greeting explanation." not in _git(["show", f"{flow.head()}:sample.py"], flow.remote)
    assert flow.publication.call_args.args[3].result in {"ERROR", "INCONCLUSIVE"}
    flow.merge.assert_not_called()
    assert _caller_snapshot(flow.repository) == before
    assert all(not root.exists() for _, _, root in flow.seen)


@pytest.mark.parametrize("try_source_edit", [False, True])
def test_scratch_probe_can_verify_original_review_candidate(flow, no_source_publication, try_source_edit):
    def run_experiment(root):
        _write_runtime_outputs(root)
        probe = root / ".agent-tmp" / "verify.py"
        probe.write_text("import runpy\nassert runpy.run_path('sample.py')['greet']() == 'hello'\n", encoding="utf-8")
        if try_source_edit:
            source = root / "sample.py"
            original = source.read_bytes()
            source.write_text('def greet():\n    return "wrong"\n', encoding="utf-8")
            rejected = subprocess.run([sys.executable, str(probe)], cwd=root, capture_output=True)
            assert rejected.returncode != 0 and b"AssertionError" in rejected.stderr
            source.write_bytes(original)
        subprocess.run([sys.executable, str(probe)], cwd=root, check=True)

    flow.reviewer.mutation = run_experiment
    before = _caller_snapshot(flow.repository)

    actions = flow.run()

    assert flow.head() == flow.initial_head, actions
    flow.publication.assert_called_once()
    flow.merge.assert_called_once()
    assert _caller_snapshot(flow.repository) == before
    assert all(not root.exists() for _, _, root in flow.seen)


@pytest.mark.parametrize("flow", ["dynamic"], indirect=True)
def test_dynamic_check_source_mutation_cannot_certify_unchanged_head(flow, no_source_publication):
    requested = json.loads(PASS_PAYLOAD)
    requested["dynamic_check_requested"] = "tests/test_sample.py"
    flow.reviewer._responses = [json.dumps(requested)]

    flow.run()

    assert flow.head() == flow.initial_head
    assert "Source changed during dynamic verification." not in _git(["show", f"{flow.head()}:sample.py"], flow.remote)
    assert flow.publication.call_args.args[3].result in {"ERROR", "INCONCLUSIVE"}
    flow.merge.assert_not_called()


@pytest.mark.parametrize("flow", ["defective"], indirect=True)
def test_interrupted_editing_reviewer_neither_publishes_nor_approves(flow):
    before = _caller_snapshot(flow.repository)
    flow.reviewer.mutation = _edit_source
    flow.reviewer.fail_after_edit = True

    actions = flow.run()

    assert flow.head() == flow.initial_head, actions
    flow.publication.assert_called_once()
    assert flow.publication.call_args.args[3].result == "ERROR"
    flow.merge.assert_not_called()
    assert _caller_snapshot(flow.repository) == before
    assert all(not root.exists() for _, _, root in flow.seen)


def _pending_strong_inputs(flow):
    from auto_coder.pr_review_cycle import ContractSnapshot, StrongPolicyIdentity
    from auto_coder.two_tier_pr_gate import TwoTierPrGate

    inputs = pr_processor.TwoTierGateInputs(
        gate=TwoTierPrGate(REPO_NAME),
        contract=ContractSnapshot(("#99",), "Issue #99 REQ-001: greet() returns the string hello."),
        policy=StrongPolicyIdentity("strong-review", "model=strong", "v1"),
        head_sha=flow.initial_head,
        base_sha=flow.base,
        head_repository=REPO_NAME,
        head_ref="feature-branch",
    )
    inputs.gate.ordinary_pass(PR_NUMBER, flow.initial_head, flow.base, inputs.contract)
    return inputs


@pytest.mark.parametrize("flow", ["defective"], indirect=True)
def test_strong_experiment_reports_original_defect_and_discards_fix(flow, no_source_publication, monkeypatch):
    runtime_binding = Mock(wraps=pr_processor.bind_review_test_workspace)
    monkeypatch.setattr(pr_processor, "bind_review_test_workspace", runtime_binding)
    inputs = _pending_strong_inputs(flow)
    before = _caller_snapshot(flow.repository)
    flow.reviewer.mutation = _edit_source
    flow.reviewer.response_factory = _strong_finding_response

    accepted, reason = pr_processor._execute_pending_strong_audit(REPO_NAME, PR_NUMBER, inputs)

    runtime_binding.assert_called_once_with(REPO_NAME, "strong")
    assert accepted, reason
    assert flow.head() == flow.initial_head
    snapshot = inputs.gate.state.snapshot(PR_NUMBER)
    assert snapshot.accepted_strong_round.verdict == "FINDINGS"
    assert [finding.finding_id for finding in snapshot.open_findings] == ["incorrect-greeting"]
    assert snapshot.completion is None
    flow.merge.assert_not_called()
    assert _caller_snapshot(flow.repository) == before
    assert all(not root.exists() for _, _, root in flow.seen)


@pytest.mark.parametrize(
    "requirement_id,requirement_text",
    [
        ("REQ-001", None),
        ("#99/REQ-001", "REQ-002: greet() returns the string hello."),
        ("#99/REQ-001", "REQ-001: greet() returns the string goodbye."),
        ("#100/REQ-001", "REQ-001: greet() returns the string hello."),
    ],
)
@pytest.mark.parametrize("flow", ["defective"], indirect=True)
def test_strong_experiment_uses_bound_requirement_id(flow, no_source_publication, requirement_id, requirement_text):
    inputs = _pending_strong_inputs(flow)
    before = _caller_snapshot(flow.repository)
    flow.reviewer.mutation = _edit_source

    def response(prompt):
        payload = json.loads(_strong_finding_response(prompt))
        payload["findings"][0].update(requirement_ids=[requirement_id], requirement_texts=[requirement_text])
        if requirement_text is None:
            del payload["findings"][0]["requirement_texts"]
        return json.dumps(payload)

    flow.reviewer.response_factory = response

    accepted, reason = pr_processor._execute_pending_strong_audit(REPO_NAME, PR_NUMBER, inputs)

    assert flow.head() == flow.initial_head
    snapshot = inputs.gate.state.snapshot(PR_NUMBER)
    if requirement_id == "#100/REQ-001":
        assert not accepted, reason
        assert snapshot.accepted_strong_round is None
    else:
        assert accepted, reason
        assert snapshot.accepted_strong_round.verdict == "FINDINGS"
        assert [(f.requirement_ids, f.requirement_texts) for f in snapshot.open_findings] == [(("#99/REQ-001",), ("greet() returns the string hello.",))]
        assert snapshot.completion is None
    flow.merge.assert_not_called()
    assert _caller_snapshot(flow.repository) == before


@pytest.mark.parametrize("editing_verdict", ["PASS", "INCONCLUSIVE", "malformed"])
def test_strong_nonblocking_or_invalid_review_cannot_publish_optional_edits(flow, no_source_publication, editing_verdict):
    inputs = _pending_strong_inputs(flow)
    before = _caller_snapshot(flow.repository)
    flow.reviewer.mutation = _optional_source_edit

    def response(prompt):
        if editing_verdict == "malformed":
            return "completed an optional source cleanup without valid review JSON"
        return json.dumps({**_strong_response_identity(prompt), "result": editing_verdict, "findings": [], "summary": "No demonstrated Requirement defect supports the optional edit."})

    flow.reviewer.response_factory = response

    accepted, reason = pr_processor._execute_pending_strong_audit(REPO_NAME, PR_NUMBER, inputs)

    assert not accepted, reason
    assert flow.head() == flow.initial_head
    snapshot = inputs.gate.state.snapshot(PR_NUMBER)
    assert snapshot.accepted_strong_round is None
    assert snapshot.active_claim is None
    assert snapshot.completion is None
    flow.merge.assert_not_called()
    assert _caller_snapshot(flow.repository) == before
    assert all(not root.exists() for _, _, root in flow.seen)


def _seed_stale_strong_finding(flow, monkeypatch):
    """A published finding at the old head, followed by a repair and policy change."""
    from auto_coder.accepted_finding_bridge import ObservedRoot, RootObservation
    from auto_coder.llm_backend_config import LLMBackendConfiguration
    from auto_coder.pr_review_cycle import Finding, RoundProvenance
    from auto_coder.pr_review_effects import AcceptedReviewPayload

    config = LLMBackendConfiguration(backend_strong_pr_adversarial_validation_order=["reviewer"])
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda *args, **kwargs: config)
    inputs = pr_processor._two_tier_gate_inputs(flow.client, REPO_NAME, flow.metadata())
    assert inputs is not None
    old_policy = replace(inputs.policy, model_options="previous strong policy")
    inputs.gate.ordinary_pass(PR_NUMBER, flow.base, flow.base, inputs.contract)
    claim = inputs.gate.state.claim_strong_audit(PR_NUMBER, RoundProvenance(flow.base, flow.base), inputs.contract, old_policy)
    finding = Finding(
        finding_id="retained-greeting",
        origin_round_id=claim.claim_id,
        requirement_ids=("#99/REQ-001",),
        requirement_texts=("greet() returns the string hello.",),
        counterexample="greet() returns placeholder at the audited head.",
        expected_behavior="greet() returns hello.",
        actual_behavior="greet() returns placeholder.",
        evidence="sample.py:2",
        affected_boundary="sample.py:greet",
        focused_regression_scenario="Call greet() and assert its returned greeting.",
    )
    strong = inputs.gate.state.record_strong_result(PR_NUMBER, claim.claim_id, "FINDINGS", "reviewer/previous-model", [finding])
    inputs.gate.state.acknowledge_publication(PR_NUMBER, strong.round_id)
    strong = inputs.gate.state.snapshot(PR_NUMBER).accepted_strong_round
    assert strong is not None
    payload = AcceptedReviewPayload.strong(REPO_NAME, PR_NUMBER, strong, (finding,))
    transport = pr_processor._GitHubReviewEffectTransport(Mock(), payload, lambda: True)
    bridge, target = pr_processor._accepted_state_inputs(REPO_NAME, flow.metadata(), flow.initial_head)
    projection = bridge.project(target, RootObservation((ObservedRoot(9001, transport.comments[0].body, True, "PRRT_retained"),), complete=True))
    assert projection.complete
    assert projection.records[0].root_comment_ids == (9001,)
    return inputs, strong, config


def _edit_on_renewed_strong(flow, mutation):
    def after_ordinary(_root):
        assert len(flow.seen) == 1
        flow.reviewer.mutation = mutation

    flow.reviewer.mutation = after_ordinary
    # The ordinary reviewer misses a real defect that independent Strong finds.
    flow.reviewer.response_factory = lambda prompt: _strong_finding_response(prompt) if "explicitly tagged PR reviewer role STRONG_AUDIT" in prompt else PASS_PAYLOAD


@pytest.mark.parametrize("flow", ["defective"], indirect=True)
def test_renewed_strong_experiment_keeps_original_head_and_open_finding(flow, monkeypatch, no_source_publication):
    inputs, strong, _config = _seed_stale_strong_finding(flow, monkeypatch)
    _edit_on_renewed_strong(flow, _edit_source)
    flow.run()

    assert flow.head() == flow.initial_head
    assert flow.reviewer.calls == ["fresh", "fresh"]
    snapshot = inputs.gate.state.snapshot(PR_NUMBER)
    assert snapshot.accepted_strong_round.round_id != strong.round_id
    assert snapshot.accepted_strong_round.verdict == "FINDINGS"
    assert "incorrect-greeting" in [finding.finding_id for finding in snapshot.open_findings]
    assert snapshot.accepted_closure is None
    assert snapshot.completion is None
    flow.merge.assert_not_called()


@pytest.mark.parametrize("changed_target", ["head", "base", "contract", "policy"])
@pytest.mark.parametrize("flow", ["defective"], indirect=True)
def test_renewed_strong_experiment_rejects_changed_target(flow, monkeypatch, changed_target):
    inputs, strong, config = _seed_stale_strong_finding(flow, monkeypatch)
    before = _caller_snapshot(flow.repository)

    def edit_and_change_target(root):
        _edit_source(root)
        if changed_target == "head":
            _git(["update-ref", "refs/heads/feature-branch", flow.base], flow.remote)
        elif changed_target == "base":
            flow.base = flow.initial_head
        elif changed_target == "contract":
            from tests import test_pr_adversarial_review_audit as audit

            audit._audit_specifications.adopt(REPO_NAME, PR_NUMBER, audit.ISSUE_NUMBER, audit.VALID_ISSUE_BODY.replace("string hello", "string hello world"))
        else:
            config.backend_strong_pr_adversarial_validation_order = ["reviewer", "new-policy-reviewer"]

    _edit_on_renewed_strong(flow, edit_and_change_target)

    actions = flow.run()

    assert flow.head() == (flow.base if changed_target == "head" else flow.initial_head), actions
    assert flow.reviewer.calls == ["fresh", "fresh"]
    snapshot = inputs.gate.state.snapshot(PR_NUMBER)
    assert snapshot.accepted_strong_round == strong
    assert [finding.finding_id for finding in snapshot.open_findings] == ["retained-greeting"]
    assert snapshot.active_claim is None
    assert snapshot.accepted_closure is None
    assert snapshot.completion is None
    flow.publication.assert_not_called()
    flow.merge.assert_not_called()
    assert _caller_snapshot(flow.repository) == before
    assert all(not root.exists() for _, _, root in flow.seen)


@pytest.mark.parametrize("flow", ["interrupted-dynamic"], indirect=True)
def test_interrupted_dynamic_check_cannot_publish_its_partial_source(flow):
    requested = json.loads(PASS_PAYLOAD)
    requested["dynamic_check_requested"] = "tests/test_sample.py"
    flow.reviewer._responses = [json.dumps(requested)]
    before = _caller_snapshot(flow.repository)

    actions = flow.run()

    assert flow.head() == flow.initial_head, actions
    assert flow.reviewer.calls == ["fresh"]
    flow.publication.assert_called_once()
    assert flow.publication.call_args.args[3].result == "ERROR"
    flow.merge.assert_not_called()
    assert _caller_snapshot(flow.repository) == before


def test_late_pending_label_prevents_ordinary_reviewer_launch_and_resumes(flow, monkeypatch):
    capture = pr_processor.capture_review_workspace

    def capture_and_pause(*args, **kwargs):
        snapshot = capture(*args, **kwargs)
        flow.client.get_pr_automation_history_strict.side_effect = lambda repo, pr: replace(flow.history(repo, pr), pending=True)
        return snapshot

    with monkeypatch.context() as patcher:
        patcher.setattr(pr_processor, "capture_review_workspace", capture_and_pause)
        flow.run()
    assert flow.last_status.outcome is PRProcessingOutcome.BLOCKED
    assert flow.last_status.retry_not_before is None
    assert flow.reviewer.calls == []
    flow.publication.assert_not_called()
    flow.merge.assert_not_called()

    flow.client.get_pr_automation_history_strict.side_effect = flow.history
    flow.run()
    assert flow.reviewer.calls == ["fresh"]
    flow.publication.assert_called_once()


def test_late_pending_label_preserves_selected_strong_wait_on_forced_retry(flow, monkeypatch):
    from auto_coder.pr_automation_guard import PRAutomationRefused
    from auto_coder.pr_review_cycle import RoundProvenance

    inputs = _pending_strong_inputs(flow)
    claim = inputs.gate.state.claim_strong_audit(PR_NUMBER, RoundProvenance(flow.initial_head, flow.base), inputs.contract, inputs.policy)
    deadline = time.time() + 3600
    inputs.gate.state.abandon_claim(PR_NUMBER, claim.claim_id, "quota wait", deadline)
    capture = pr_processor.capture_review_workspace

    def capture_and_pause(*args, **kwargs):
        snapshot = capture(*args, **kwargs)
        flow.client.get_pr_automation_history_strict.side_effect = lambda repo, pr: replace(flow.history(repo, pr), pending=True)
        return snapshot

    monkeypatch.setattr(pr_processor, "capture_review_workspace", capture_and_pause)
    with pytest.raises(PRAutomationRefused, match="pending label"):
        pr_processor._execute_pending_strong_audit(REPO_NAME, PR_NUMBER, inputs, allow_retry_override=True, admit_review=lambda: pr_processor._require_pr_automation(flow.client, REPO_NAME, PR_NUMBER))
    state = inputs.gate.state.snapshot(PR_NUMBER)
    assert state.active_claim is None
    assert state.accepted_strong_round is None
    assert (state.waiting_reason, state.retry_not_before) == ("quota wait", deadline)
    assert flow.reviewer.calls == []
