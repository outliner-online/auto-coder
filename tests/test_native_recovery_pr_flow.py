"""Native environment recovery through the ordinary PR processing boundary.

The fixture runs real Git worktrees, fixed preparation/readiness commands, the
native runner, validator, attempt store, acceptance and publication ordering.
Only GitHub responses and model transport are controlled.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable
from unittest.mock import Mock

import pytest

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.adversarial_validator import format_adversarial_validation_comment
from auto_coder.automation_config import ProcessedPRResult, PRProcessingOutcome
from auto_coder.dashboard_detail import evidence_rows
from auto_coder.execution_trace import TraceCollector, get_trace_collector
from auto_coder.github_app_reviewer import ReviewPublicationResult
from auto_coder.pr_processor import _handle_pr_merge
from auto_coder.reviewer_session_registry import ReviewerSessionRegistry
from tests.test_pr_adversarial_review_audit import PR_NUMBER, REPO_NAME, _build_backend_manager, _build_github_client, _build_pr_data, _git, _static_worktree, _wire_backend, audit_store  # noqa: F401
from tests.test_pr_adversarial_validation_evidence import RecordingReviewer, _issue_body, _verification_scenario, _verified_payload


@pytest.fixture(autouse=True)
def _real_commands(_use_real_commands):
    """Git and native command observations are the production proof boundary."""


@dataclass
class RecoveryFlow:
    scenario: object
    monkeypatch: pytest.MonkeyPatch
    root: Path
    clock: list[float]
    events_path: Path
    ready_path: Path
    native_reviews: list[dict] = field(default_factory=list)
    published_results: list[object] = field(default_factory=list)
    worktrees: list[Path] = field(default_factory=list)
    merge: Mock = field(default_factory=Mock)
    publication_transform: Callable[[dict], None] | None = None
    publication_crash: bool = False
    model_hook: Callable[[str], None] | None = None

    @property
    def attempts(self):
        return AdversarialValidationAttemptRepository(REPO_NAME)

    @property
    def record(self):
        return self.attempts.get_native_recovery(PR_NUMBER, self.scenario.head_sha)

    def history(self):
        return json.loads(self.attempts.storage_path.read_text())["attempts"]

    def events(self):
        return [json.loads(line) for line in self.events_path.read_text().splitlines()] if self.events_path.exists() else []

    def append_event(self, stage):
        with self.events_path.open("a") as stream:
            stream.write(json.dumps({"stage": stage}) + "\n")

    def stages(self):
        return [event["stage"] for event in self.events()]

    def ready(self):
        self.ready_path.touch()

    def run(self, *, force=False):
        status = ProcessedPRResult(pr_data=self.scenario.pr_data)
        collector = get_trace_collector()
        with collector.start_execution(REPO_NAME, "pr", PR_NUMBER, origin="durable-invalidation-worker"):
            actions = _handle_pr_merge(self.scenario.client, REPO_NAME, self.scenario.pr_data, self.scenario.config, {}, force_adversarial_validation=force, processing_status=status)
        return actions, status

    def restart(self):
        """Discard model transport; durable state and native observations survive."""
        self.install_reviewer([_verified_payload(["#99/REQ-001"])])
        ReviewerSessionRegistry().invalidate_transport_for_pr(REPO_NAME, PR_NUMBER)
        assert self.attempts.storage_path.is_file()

    def install_reviewer(self, responses):
        flow = self

        class Reviewer(RecordingReviewer):
            def _run_llm_cli(self, prompt, is_noedit=False):
                flow.append_event("model")
                if flow.model_hook is not None:
                    flow.model_hook(prompt)
                return super()._run_llm_cli(prompt, is_noedit=is_noedit)

        reviewer = Reviewer("reviewer", responses=responses, session_id=None)
        self.scenario.reviewer = reviewer
        self.scenario.manager = _build_backend_manager(self.monkeypatch, {"reviewer": reviewer}, "reviewer")
        _wire_backend(self.monkeypatch, self.scenario.manager)

    def publish(self, repository, number, head, result, **kwargs):
        assert (repository, number, head) == (REPO_NAME, PR_NUMBER, self.scenario.head_sha)
        native = {
            "id": 8000 + len(self.native_reviews),
            "body": format_adversarial_validation_comment(result, head),
            "commit_id": head,
            "state": "APPROVED" if result.result == "PASS" else "CHANGES_REQUESTED" if result.result in {"NEEDS_FIX", "NEEDS_TESTS"} else "COMMENTED",
            "user": {"login": "auto-coder-reviewer[bot]", "id": 701},
        }
        if self.publication_transform is not None:
            self.publication_transform(native)
        self.native_reviews.append(native)
        self.published_results.append(result)
        if self.publication_crash:
            raise SimulatedPublicationCrash()
        return ReviewPublicationResult(True, "COMMENT", "")


class SimulatedPublicationCrash(BaseException):
    """The remote accepted publication; the process exited before bookkeeping."""


@pytest.fixture
def recovery_flow(tmp_path, monkeypatch, audit_store):
    monkeypatch.setattr(TraceCollector, "_instance", None)
    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="test")
    events = tmp_path / "native-events.jsonl"
    ready = tmp_path / "environment-ready"
    pause = tmp_path / "pause-preparation"
    entered = tmp_path / "preparation-entered"
    release = tmp_path / "release-preparation"
    emit = "with Path(" + repr(str(events)) + ").open('a') as stream: stream.write(json.dumps({'stage': stage, 'cwd': str(Path.cwd()), 'argv': sys.argv[1:]}) + '\\n')\n"
    runner = (
        "#!" + sys.executable + "\n" "from pathlib import Path\nimport json, runpy, sys\n" "stage = 'readiness' if sys.argv[1:] == ['--version'] else 'test'\n" + emit + "if stage == 'readiness':\n    print('fixture-native-runner 1')\nelse:\n    runpy.run_path(sys.argv[1], run_name='__main__')\n"
    )
    preparation = (
        "from pathlib import Path\nimport json, sys, time\nstage = 'prepare'\n"
        + emit
        + "if Path("
        + repr(str(pause))
        + ").exists():\n"
        + "    Path("
        + repr(str(entered))
        + ").touch()\n"
        + "    deadline = time.monotonic() + 20\n"
        + "    while not Path("
        + repr(str(release))
        + ").exists():\n"
        + "        assert time.monotonic() < deadline, 'preparation fixture not released'\n"
        + "        time.sleep(0.01)\n"
        + "if not Path("
        + repr(str(ready))
        + ").exists():\n    raise SystemExit(7)\n"
        + "tool = Path('.agent-tmp/native-runner')\ntool.parent.mkdir(exist_ok=True)\n"
        + "tool.write_text("
        + repr(runner)
        + ")\ntool.chmod(0o755)\n"
    )
    test = scenario.repo / "tests/test_verification.py"
    test.write_text("import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path.cwd()))\nfrom sample import greet\nassert greet() == 'hello'\nprint('recovered-native-result-3149')\n")
    _git(["add", "tests/test_verification.py"], scenario.repo)
    _git(["commit", "--amend", "--no-edit", "-q"], scenario.repo)
    scenario.head_sha = _git(["rev-parse", "HEAD"], scenario.repo)
    scenario.client = _build_github_client(scenario.head_sha, issue_body=_issue_body(1), repo=scenario.repo)
    scenario.pr_data = _build_pr_data(scenario.head_sha, repo=scenario.repo)
    scenario.client.get_issue_timeline_strict.return_value = []
    scenario.config.VALIDATION_RUNNER_PROFILES = (replace(scenario.config.VALIDATION_RUNNER_PROFILES[0], argv=(".agent-tmp/native-runner",), timeout_seconds=30, prepare_argv=(sys.executable, "-B", "-c", f"exec({preparation!r})"), readiness_argv=(".agent-tmp/native-runner", "--version")),)
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    flow = RecoveryFlow(scenario, monkeypatch, tmp_path, clock, events, ready)
    initial = json.loads(_verified_payload(["#99/REQ-001"]))
    initial["dynamic_check_requested"] = "tests/test_verification.py"
    flow.install_reviewer([json.dumps(initial)])
    scenario.client.get_pr_reviews_strict.side_effect = lambda *_a, **_k: list(flow.native_reviews)
    monkeypatch.setattr("auto_coder.pr_processor.publish_adversarial_review", flow.publish)
    monkeypatch.setattr("auto_coder.pr_processor._merge_pr", flow.merge)

    @contextmanager
    def worktree(*_args, **_kwargs):
        path = tmp_path / f"review-worktree-{len(flow.worktrees)}"
        _git(["worktree", "add", "--detach", str(path), scenario.head_sha], scenario.repo)
        flow.worktrees.append(path)
        try:
            with _static_worktree(path):
                yield str(path)
        finally:
            _git(["worktree", "remove", "--force", str(path)], scenario.repo)

    monkeypatch.setattr("auto_coder.pr_processor.isolated_pr_head_worktree", worktree)
    return flow


def assert_recovery_evidence(record, effect):
    """The detail view must retain the individual transition's actual facts."""
    snapshot = get_trace_collector().get_snapshot(repository=REPO_NAME, item_type="pr", item_number=PR_NUMBER)
    matching = [event for event in snapshot.events if event.stage_id == "pr.adversarial-validation" and event.facts.get("effect") == effect]
    assert matching, effect
    event = matching[-1]
    expected = {
        "effect": effect,
        "origin_attempt_id": record.identity.attempt_id,
        "origin_attempt_sequence": record.identity.attempt_sequence,
        "examined_head": record.identity.request.head_sha,
        "environment_recovery_phase": record.phase,
        "environment_recheck_deadline": record.retry_not_before,
        "environment_recheck_outcome": record.recheck_outcome,
        "successor_attempt_id": record.successor_attempt_id,
        "successor_attempt_sequence": record.successor_sequence,
    }
    assert {key: event.facts[key] for key in expected} == expected
    rows = evidence_rows([event])
    assert len(rows) == 1 and rows[0]["outcome"] == "deferred"
    for key, value in expected.items():
        displayed = "(not recorded)" if value is None else str(value)
        assert f"{key}: {displayed}" in rows[0]["facts"].splitlines()


def pending_origin(flow):
    actions, status = flow.run()
    record = flow.record
    assert record is not None, actions
    assert record.phase == "pending", (record, actions)
    assert record.retry_not_before is not None and record.retry_not_before > flow.clock[0]
    assert status.outcome is PRProcessingOutcome.DEFERRED and status.error is None
    assert status.retry_not_before == actions.retry_not_before == record.retry_not_before
    assert flow.stages() == ["model", "prepare"]
    assert len(flow.native_reviews) == 1
    assert flow.native_reviews[0]["state"] == "COMMENTED"
    assert flow.published_results[0].result == "INCONCLUSIVE"
    assert flow.published_results[0].verification_execution.started is False
    flow.merge.assert_not_called()
    assert_recovery_evidence(record, "native-environment-recheck-scheduled")
    return record


def test_environment_recovery_runs_exact_native_check_before_fresh_adjudication(recovery_flow):
    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    early, status = flow.run()
    assert flow.record == original, early
    assert status.retry_not_before == original.retry_not_before
    assert_recovery_evidence(original, "native-environment-recovery-wait")
    assert flow.stages() == ["model", "prepare"]
    flow.ready()
    flow.clock[0] = original.retry_not_before + 1

    def check_input(prompt):
        assert flow.stages() == ["model", "prepare", "prepare", "readiness", "test", "model"]
        assert "recovered-native-result-3149" in prompt
        assert "#99/REQ-001" in prompt
        assert "tests/test_verification.py" in prompt

    flow.model_hook = check_input
    actions, _status = flow.run()
    record = flow.record
    assert record.phase == "consumed", actions
    assert record.identity == original.identity and record.retry_not_before == original.retry_not_before
    assert record.successor_attempt_id != original.identity.attempt_id
    assert record.successor_sequence > original.identity.attempt_sequence
    assert len(flow.history()) == 2
    assert flow.scenario.reviewer.calls == ["fresh"]
    stages = [event for event in flow.events() if "cwd" in event]
    assert stages[0]["cwd"] != stages[1]["cwd"]
    assert len({event["cwd"] for event in stages[1:]}) == 1
    assert stages[-1]["argv"] == ["tests/test_verification.py"]
    assert flow.published_results[-1].verification_execution.returncode == 0
    assert flow.published_results[-1].verification_execution.adjudication_status == "completed"
    assert flow.published_results[-1].result == "PASS"
    assert_recovery_evidence(record, "native-environment-recovery-admitted")
    flow.restart()
    flow.run()
    assert flow.stages().count("test") == 1 and len(flow.history()) == 2


def test_environment_recovery_failed_recheck_is_spent_without_another_timer(recovery_flow):
    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    flow.clock[0] = original.retry_not_before + 1
    actions, status = flow.run()
    assert flow.record.phase == "spent", actions
    assert flow.record.recheck_outcome == "unavailable"
    assert_recovery_evidence(flow.record, "native-environment-recheck-failed")
    assert flow.stages() == ["model", "prepare", "prepare"]
    assert status.retry_not_before is None
    assert len(flow.history()) == 1 and len(flow.native_reviews) == 1
    flow.ready()
    for _ in range(2):
        flow.restart()
        flow.clock[0] += 3600
        actions, status = flow.run()
        assert status.retry_not_before is None, actions
        assert flow.record.phase == "spent"
    assert flow.stages() == ["model", "prepare", "prepare"]
    flow.merge.assert_not_called()


def test_environment_recovery_at_review_cap_neither_starts_review_nor_merges(recovery_flow):
    flow = recovery_flow
    original = pending_origin(flow)
    flow.ready()
    flow.restart()
    flow.scenario.config.MAX_ADVERSARIAL_VALIDATIONS = 1
    flow.clock[0] = original.retry_not_before + 1
    actions, status = flow.run()
    assert flow.stages() == ["model", "prepare"], actions
    assert len(flow.history()) == len(flow.native_reviews) == 1
    assert status.outcome in {PRProcessingOutcome.BLOCKED, PRProcessingOutcome.DEFERRED}
    assert status.error is None
    flow.merge.assert_not_called()


@pytest.mark.parametrize("mismatch", ["author", "attempt", "commit", "state"])
def test_environment_recovery_requires_exact_native_publication(recovery_flow, mismatch):
    flow = recovery_flow

    def alter(review):
        if mismatch == "author":
            review["user"]["login"] = "unrelated-reviewer[bot]"
        elif mismatch == "attempt":
            review["body"] = review["body"].replace("validation-attempt:v1:1:", "validation-attempt:v1:9:")
        elif mismatch == "commit":
            review["commit_id"] = "f" * 40
        else:
            review["state"] = "APPROVED"

    flow.publication_transform = alter
    flow.run()
    assert flow.record is None or flow.record.phase != "pending"
    assert flow.stages() == ["model", "prepare"]
    assert len(flow.history()) == 1
    flow.merge.assert_not_called()


def test_environment_recovery_reconciles_remote_publication_after_process_crash(recovery_flow):
    flow = recovery_flow
    flow.publication_crash = True
    with pytest.raises(SimulatedPublicationCrash):
        flow.run()
    assert len(flow.native_reviews) == 1 and flow.stages() == ["model", "prepare"]
    flow.publication_crash = False
    flow.restart()
    flow.clock[0] += 120
    actions, status = flow.run()
    record = flow.record
    assert record is not None and record.phase == "pending", actions
    assert status.retry_not_before == record.retry_not_before
    assert len(flow.native_reviews) == 1 and len(flow.history()) == 1
    assert flow.stages() == ["model", "prepare"]
    flow.run()
    assert flow.record == record
    flow.merge.assert_not_called()


def test_environment_recovery_preserves_pending_during_metadata_outage(recovery_flow):
    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    flow.clock[0] = original.retry_not_before + 1
    flow.scenario.client.get_issue_timeline_strict.side_effect = RuntimeError("temporary timeline outage")
    actions, status = flow.run()
    assert flow.record == original, actions
    assert status.outcome is PRProcessingOutcome.DEFERRED and status.retry_not_before is not None
    assert flow.stages() == ["model", "prepare"]
    flow.scenario.client.get_issue_timeline_strict.side_effect = None
    flow.scenario.client.get_issue_timeline_strict.return_value = []
    flow.ready()
    flow.run()
    assert flow.record.phase == "consumed"


@pytest.mark.parametrize("drift", ["profile", "opening", "attempt"])
def test_environment_recovery_rejects_confirmed_supersession(recovery_flow, drift):
    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    flow.ready()
    flow.clock[0] = original.retry_not_before + 1
    if drift == "profile":
        profile = flow.scenario.config.VALIDATION_RUNNER_PROFILES[0]
        flow.scenario.config.VALIDATION_RUNNER_PROFILES = (replace(profile, timeout_seconds=profile.timeout_seconds + 1),)
    elif drift == "opening":
        flow.scenario.client.get_issue_timeline_strict.return_value = [{"event": "reopened", "id": 35}]
    else:
        flow.attempts.start(PR_NUMBER, flow.scenario.head_sha)
    actions, _status = flow.run()
    assert flow.record.phase == "invalidated", actions
    assert flow.stages() == ["model", "prepare"]
    assert len(flow.native_reviews) == 1
    flow.merge.assert_not_called()


@pytest.mark.parametrize("supersede", [False, True])
def test_environment_recovery_contender_cannot_repeat_reserved_preparation(recovery_flow, supersede):
    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    flow.ready()
    flow.clock[0] = original.retry_not_before + 1
    (flow.root / "pause-preparation").touch()
    failures = []

    def first_controller():
        try:
            flow.run()
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=first_controller)
    worker.start()
    entered = flow.root / "preparation-entered"
    deadline = time.monotonic() + 15
    try:
        while not entered.exists() and worker.is_alive() and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        assert entered.exists(), failures
        assert flow.record.phase == "reserved"
        contender, _status = flow.run()
        assert flow.stages() == ["model", "prepare", "prepare"], contender
        if supersede:
            flow.attempts.start(PR_NUMBER, flow.scenario.head_sha)
    finally:
        (flow.root / "release-preparation").touch()
        worker.join(timeout=20)
    assert not worker.is_alive() and not failures
    if supersede:
        assert flow.stages().count("test") == 0
        assert flow.stages().count("model") == 1
        assert len(flow.native_reviews) == 1
        flow.merge.assert_not_called()
    else:
        assert flow.stages().count("prepare") == 2
        assert flow.stages().count("test") == 1
        assert flow.stages().count("model") == 2
        assert flow.record.phase == "consumed"


def test_environment_recovery_success_keeps_the_independent_final_ci_gate(recovery_flow, monkeypatch):
    from tests.ci_observation_fakes import authoritative_ci_status

    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    flow.ready()
    flow.clock[0] = original.retry_not_before + 1
    green = authoritative_ci_status(success=True, ids=[1])
    red = authoritative_ci_status(success=False, ids=[1])

    def current_ci(*args, **kwargs):
        return (red if flow.stages().count("model") == 2 else green)(*args, **kwargs)

    monkeypatch.setattr("auto_coder.pr_processor._check_github_actions_status", current_ci)
    actions, _status = flow.run()
    assert flow.record.phase == "consumed", actions
    assert flow.stages().count("test") == 1 and flow.stages().count("model") == 2
    assert flow.published_results[-1].result == "PASS"
    assert any("CI" in action and "merge" in action.lower() for action in actions), actions
    flow.merge.assert_not_called()


def test_recovered_review_superseded_after_native_execution_preserves_newer_state(recovery_flow):
    from auto_coder.effective_decision_application import EffectiveDecisionStore, RetainedDecision

    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    flow.ready()
    flow.clock[0] = original.retry_not_before + 1
    registry = ReviewerSessionRegistry()
    decisions = EffectiveDecisionStore(REPO_NAME)
    newer = {}

    def accept_independent_attempt(prompt):
        # The selected test really finished before this external reviewer callback.
        assert flow.stages() == ["model", "prepare", "prepare", "readiness", "test", "model"]
        assert "recovered-native-result-3149" in prompt
        assert flow.record.phase == "consumed"
        independent = flow.attempts.start(PR_NUMBER, flow.scenario.head_sha)
        flow.attempts.finish(independent.attempt_id, "INCONCLUSIVE")
        prior_checkpoint = flow.published_results[0].reviewer_session_checkpoint
        assert prior_checkpoint is not None
        registry.save(replace(prior_checkpoint, session_id="newer-independent-reviewer-session"))
        decisions.save(
            RetainedDecision(
                repository=REPO_NAME,
                pr_number=PR_NUMBER,
                head_sha=flow.scenario.head_sha,
                base_sha=original.identity.request.base_sha,
                status="INCONCLUSIVE",
                next_action="RECONCILIATION",
                attempt_id=independent.attempt_id,
                attempt_sequence=independent.sequence,
                wait_reason="The independent ordinary result owns this checkpoint",
            )
        )
        newer.update(attempt=flow.attempts.get(independent.attempt_id), checkpoint=registry.path.read_bytes(), decision=decisions.storage_path.read_bytes())

    flow.model_hook = accept_independent_attempt
    actions, _status = flow.run()
    assert newer, actions
    assert flow.attempts.latest_sequence(PR_NUMBER, flow.scenario.head_sha) == newer["attempt"].sequence
    assert flow.attempts.get(newer["attempt"].attempt_id) == newer["attempt"]
    assert registry.path.read_bytes() == newer["checkpoint"]
    assert decisions.storage_path.read_bytes() == newer["decision"]
    assert len(flow.history()) == 3
    assert len(flow.native_reviews) == 1
    assert flow.scenario.reviewer.calls == ["fresh"]
    assert flow.stages() == ["model", "prepare", "prepare", "readiness", "test", "model"]
    assert actions.disposition.value == "RECONCILIATION_WAIT"
    assert any("newer attempt is already applicable" in action for action in actions)
    flow.merge.assert_not_called()

    # Its result and real process receipt remain history, with no accepted effect.
    successor_id = flow.record.successor_attempt_id
    records = flow.scenario.store.get_recent_history(REPO_NAME, limit=10).records
    recovered = next(record for record in records if record.native_report.get("attempt_id") == successor_id)
    receipt = recovered.native_report["verification_execution"]
    assert recovered.native_verdict == "PASS"
    assert receipt["started"] is True and receipt["completed"] is True
    assert receipt["returncode"] == 0 and receipt["adjudication_status"] == "completed"
    assert [effect.disposition for effect in recovered.effects] == ["superseded"]
    assert recovered.effects[0].details["phase"] == "pre-publication"
    evidence = flow.scenario.store.get_validation_evidence(REPO_NAME, str(PR_NUMBER), attempt_id=successor_id)
    saved_receipt = evidence.producer.payload["verification_execution"]
    for receipt_field in ("execution_kind", "requested_target", "started", "completed", "returncode", "adjudication_status"):
        assert saved_receipt[receipt_field] == receipt[receipt_field]
    for receipt_field in ("profile_digest", "configuration_digest", "request_digest", "expected_sha", "requested_target", "translated_target"):
        assert saved_receipt["preparation"][receipt_field] == receipt["preparation"][receipt_field]


def test_environment_recovery_preserves_wake_when_admission_confirmation_is_unavailable(recovery_flow):
    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    flow.ready()
    flow.clock[0] = original.retry_not_before + 1
    timeline = flow.scenario.client.get_issue_timeline_strict
    timeline.reset_mock()
    # Opening capture and the first recovery confirmation succeed. The next
    # authoritative timeline read fails at admission, before any reservation.
    timeline.side_effect = [[], [], RuntimeError("admission timeline temporarily unavailable")]

    actions, status = flow.run()

    assert timeline.call_count == 3
    assert any("Environment recovery admission could not be confirmed" in action for action in actions)
    assert flow.record == original
    assert flow.record.phase == "pending" and not flow.record.reservation_id
    assert status.outcome is PRProcessingOutcome.DEFERRED and status.error is None
    assert status.retry_not_before == actions.retry_not_before > flow.clock[0]
    assert flow.stages() == ["model", "prepare"]
    assert len(flow.history()) == len(flow.native_reviews) == 1
    assert_recovery_evidence(original, "native-environment-recovery-wait")
    flow.merge.assert_not_called()

    timeline.side_effect = None
    timeline.return_value = []
    flow.clock[0] = status.retry_not_before + 1
    flow.run()
    assert flow.record.phase == "consumed"
    assert flow.record.identity == original.identity
    assert flow.record.retry_not_before == original.retry_not_before
    assert flow.stages() == ["model", "prepare", "prepare", "readiness", "test", "model"]
    assert len(flow.history()) == 2


def test_unretained_recovered_pass_remains_nonpassing_at_review_cap(recovery_flow, monkeypatch):
    import os

    from auto_coder.deferred_pr_validation import DeferredPRValidationStore
    from auto_coder.effective_decision_application import EffectiveDecisionStore

    flow = recovery_flow
    original = pending_origin(flow)
    flow.restart()
    flow.ready()
    flow.clock[0] = original.retry_not_before + 1
    proposals = DeferredPRValidationStore(REPO_NAME)
    sessions = ReviewerSessionRegistry()
    accepted_checkpoint = sessions.path.read_bytes() if sessions.path.exists() else None
    armed = [False]
    attempted_writes = []
    replace_file = os.replace

    def fail_successor_retention(source, destination):
        if Path(destination) == proposals.storage_path and armed[0]:
            attempted_writes.append(Path(source))
            raise OSError("The recovered proposal could not be durably replaced")
        return replace_file(source, destination)

    def after_real_test(prompt):
        assert flow.stages() == ["model", "prepare", "prepare", "readiness", "test", "model"]
        assert "recovered-native-result-3149" in prompt
        armed[0] = True

    flow.model_hook = after_real_test
    with monkeypatch.context() as failure:
        failure.setattr("auto_coder.deferred_pr_validation.os.replace", fail_successor_retention)
        actions, _status = flow.run()

    record = flow.record
    successor = flow.attempts.get(record.successor_attempt_id)
    assert attempted_writes, actions
    assert record.phase == "consumed" and record.identity == original.identity
    assert successor.status == "AWAITING_ACCEPTANCE"
    assert flow.attempts.latest_published_sequence(PR_NUMBER, flow.scenario.head_sha) == original.identity.attempt_sequence
    assert proposals.load(PR_NUMBER) is None
    assert (sessions.path.read_bytes() if sessions.path.exists() else None) == accepted_checkpoint
    assert EffectiveDecisionStore(REPO_NAME).load(PR_NUMBER).attempt_id == original.identity.attempt_id
    assert len(flow.native_reviews) == 1 and len(flow.history()) == 2
    flow.merge.assert_not_called()

    flow.restart()
    flow.scenario.config.MAX_ADVERSARIAL_VALIDATIONS = 1
    flow.clock[0] += 3600
    actions, status = flow.run()
    assert flow.record == record
    assert status.outcome is PRProcessingOutcome.DEFERRED and status.retry_not_before is None
    assert status.error is None
    assert any("review limit blocks environment recovery" in action for action in actions)
    assert flow.stages() == ["model", "prepare", "prepare", "readiness", "test", "model"]
    assert len(flow.native_reviews) == 1 and len(flow.history()) == 2
    assert (sessions.path.read_bytes() if sessions.path.exists() else None) == accepted_checkpoint
    flow.merge.assert_not_called()
    recovered = next(item for item in flow.scenario.store.get_recent_history(REPO_NAME, limit=10).records if item.native_report.get("attempt_id") == successor.attempt_id)
    assert recovered.native_verdict == "PASS"
    assert recovered.native_report["verification_execution"]["completed"] is True
    assert recovered.native_report["verification_execution"]["returncode"] == 0
