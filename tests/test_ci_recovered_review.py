"""Offline scheduler/public-CLI recovery: native evidence fakes, durable receipts."""

import json
from dataclasses import replace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from auto_coder import development_review_supervisor as module
from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.cli_commands_main import process_issues
from auto_coder.github_app_reviewer import ReviewPublicationResult
from tests.ci_observation_fakes import authoritative_ci_status
from tests.test_development_review_supervisor import HEAD, OTHER, pr, rig  # noqa: F401
from tests.test_review_without_merge import NUMBER, cli_review  # noqa: F401

NATIVE_GITHUB = module.GitHub
COMPOSE = ".github/workflows/ci-onprem.yml"
COMPOSE_BASELINE = f"{HEAD}:8:100:1:{COMPOSE}"


class SiblingNative:
    """Fake native REST boundary; the production workflow selector remains real."""

    def __init__(self):
        self.api = object.__new__(NATIVE_GITHUB)
        self.api.get = self.get
        self.api.pages = self.pages
        self.api.reviewer_login = module.BOT
        self.api.account_id = 17
        self.reviews = []
        self.reads = []
        self.primary = self.run(200, 1, 7, ".github/workflows/ci.yml", "success")
        self.failed = self.run(100, 1, 8, COMPOSE, "failure")
        self.latest = dict(self.failed)
        self.definition = {"id": 8, "path": COMPOSE, "name": "On-premises Compose", "state": "active"}

    def run(self, run, attempt, workflow, path, conclusion):
        return {"id": run, "run_attempt": attempt, "workflow_id": workflow, "path": path, "name": module.WORKFLOWS[path], "head_sha": HEAD, "event": "pull_request", "status": "completed", "conclusion": conclusion, "repository": {"full_name": module.REPO}, "pull_requests": [{"number": NUMBER}]}

    def get(self, suffix, **query):
        self.reads.append(suffix)
        if suffix == f"pulls/{NUMBER}":
            return pr(NUMBER)
        if suffix == "actions/workflows/8":
            return self.definition
        if suffix == "actions/workflows/7":
            return {"id": 7, "path": ".github/workflows/ci.yml", "name": "CI", "state": "active"}
        if suffix == "actions/runs/100/attempts/1":
            return self.failed
        if suffix == "actions/runs/200":
            return self.primary
        if suffix == f"actions/runs/{self.latest['id']}":
            return self.latest
        raise AssertionError(suffix)

    def pages(self, suffix, key=None, **query):
        self.reads.append(suffix)
        old_green = self.run(99, 1, 8, COMPOSE, "success")
        if suffix == "actions/runs":
            return [self.primary, old_green, self.latest]
        if suffix == "actions/workflows/8/runs":
            return [old_green, self.latest]
        if suffix == "actions/workflows/7/runs":
            return [self.primary]
        if suffix == f"pulls/{NUMBER}/reviews":
            return self.reviews
        raise AssertionError(suffix)


def historical_receipt(rig, *, scoped=True):
    receipt = repair_receipt(rig)
    module.write_json(receipt / "attempt.json", {"repository": module.REPO, "number": NUMBER, "head": HEAD, "state": "uncertain"})
    module.write_json(receipt / "outcome.json", {"exit": 0, "state": "uncertain"})
    if not scoped:
        value = json.loads((receipt / "result.json").read_text())
        del value["independent_review"]
        module.write_json(receipt / "result.json", value)
    return receipt


def explicit_args(rig):
    return rig.args + ["--only", str(NUMBER), "--expected-head", HEAD, "--recover-workflow", COMPOSE, "--workflow-id", "8", "--failed-run", "100", "--failed-attempt", "1"]


def reserved_receipt(rig, baseline):
    root = rig.state / module.REPO / str(NUMBER) / HEAD
    if not root.exists():
        repair_receipt(rig)
        value = json.loads((root / "attempt.json").read_text())
        value["failure_baseline"] = baseline
        module.write_json(root / "attempt.json", value)
    path = root / "recovered-review/attempt.json"
    if not path.exists():
        path.parent.mkdir()
        module.write_json(path, {"repository": module.REPO, "number": NUMBER, "head": HEAD, "state": "uncertain", "route": "native_review", "recovery_baseline": baseline, "history_digest": module.history_digest(root), "ci_run_id": 101 if baseline == COMPOSE_BASELINE else 11, "ci_attempt": 1})
    return path


@pytest.mark.parametrize("cli_review", [module.REPO], indirect=True)
@pytest.mark.parametrize("rerun", [False, True])
def test_historical_sibling_recovery_joins_native_supervisor_cli_claimed_review_publication(rig, cli_review, monkeypatch, rerun):
    from auto_coder.pr_processor import ClaimedReviewThreadGateState
    from auto_coder.review_thread_validation import ClaimedReviewThread

    native = SiblingNative()
    monkeypatch.setattr(module, "GitHub", lambda *args: native.api)
    receipt = historical_receipt(rig)
    original = {p.name: p.read_bytes() for p in receipt.iterdir()}
    cli_review.threads.return_value = ClaimedReviewThreadGateState(claimed=(ClaimedReviewThread(thread_id="claimed-addressed", root_comment_database_id=901, root_author_login="maintainer", original_finding="Check the controlled behavior", claim_evidence="Addressed in this head"),))
    review = cli_review.runner.side_effect
    cli_review.runner.side_effect = lambda *args, **kwargs: replace(review(*args, **kwargs), result="INCONCLUSIVE", summary="Independent review retains the addressed claim for ordinary closure")
    cli_review.ci.side_effect = authoritative_ci_status(success=False, ids=[100])

    def child(settings, number, attempt, env, descriptors):
        reservation = json.loads((attempt / "attempt.json").read_text())
        assert reservation["recovery_baseline"] == COMPOSE_BASELINE
        assert original == {name: (receipt / name).read_bytes() for name in original}
        result = cli_review.invoke(recovery=reservation["recovery_baseline"], recovery_receipt=attempt / "attempt.json", result_file=attempt / "result.json")
        rig.calls.append(result)
        if cli_review.publisher.call_count:
            native.reviews.append({"commit_id": HEAD, "user": {"login": module.BOT, "id": 17}, "state": "COMMENTED", "submitted_at": "2026-12-12T00:00:00Z"})
        return 0

    monkeypatch.setattr(module, "run_child", child)
    with patch("auto_coder.pr_processor._dispatch_codex_ci_failure_repair") as repair, patch("auto_coder.pr_processor._dispatch_effective_correction") as correction, patch("auto_coder.pr_processor._delegate_cloud_review_thread_repair") as thread_repair:
        # Primary is already green/newer throughout. Neither its replay nor an
        # older sibling green permits a reservation while the sibling is red.
        for _ in range(2):
            assert module.main(explicit_args(rig)) == 0
            assert not (receipt / "recovered-review").exists()
        native.latest = native.run(100 if rerun else 101, 2 if rerun else 1, 8, COMPOSE, "success")
        cli_review.ci.side_effect = authoritative_ci_status(success=True, ids=[101])
        assert module.main(explicit_args(rig)) == 0
        assert cli_review.runner.call_count == cli_review.publisher.call_count == 1, rig.calls
        assert json.loads((receipt / "recovered-review/outcome.json").read_text()) == {"exit": 0, "state": "native_review_observed"}
        for _ in range(2):
            assert module.main(explicit_args(rig)) == 0
        native.latest = dict(native.failed)
        assert module.main(explicit_args(rig)) == 0
    assert len(rig.calls) == 1
    assert original == {name: (receipt / name).read_bytes() for name in original}
    repair.assert_not_called()
    correction.assert_not_called()
    thread_repair.assert_not_called()
    cli_review.merge.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "unscoped_history",
        "missing_scope",
        "known_publication",
        "unknown_review",
        "started_review",
        "wrong_repo",
        "wrong_pr",
        "wrong_head",
        "wrong_workflow",
        "wrong_path",
        "wrong_definition",
        "success_wrong_workflow",
        "success_wrong_pr",
        "baseline_green",
        "baseline_attempt",
        "pending",
        "ordinary_failure",
    ],
)
@pytest.mark.parametrize("cli_review", [module.REPO], indirect=True)
def test_explicit_sibling_recovery_preserves_uncertainty_and_native_identity(rig, cli_review, monkeypatch, fault):
    native = SiblingNative()
    monkeypatch.setattr(module, "GitHub", lambda *args: native.api)
    receipt = historical_receipt(rig, scoped=fault != "unscoped_history")
    native.latest = native.run(101, 1, 8, COMPOSE, "success")
    if fault in {"wrong_repo", "wrong_pr", "wrong_head", "wrong_workflow", "wrong_path", "baseline_green", "baseline_attempt"}:
        key, value = {
            "wrong_repo": ("repository", {"full_name": "other/repository"}),
            "wrong_pr": ("pull_requests", [{"number": NUMBER + 1}]),
            "wrong_head": ("head_sha", OTHER),
            "wrong_workflow": ("workflow_id", 9),
            "wrong_path": ("path", ".github/workflows/ci.yml"),
            "baseline_green": ("conclusion", "success"),
            "baseline_attempt": ("run_attempt", 2),
        }[fault]
        native.failed[key] = value
    elif fault == "pending":
        native.latest.update(status="queued", conclusion=None)
    elif fault == "started_review":
        AdversarialValidationAttemptRepository(module.REPO).start(NUMBER, HEAD)
    elif fault == "unknown_review":
        value = json.loads((receipt / "result.json").read_text())
        value["independent_review"]["state"] = "unknown"
        module.write_json(receipt / "result.json", value)
    elif fault == "missing_scope":
        value = json.loads((receipt / "attempt.json").read_text())
        del value["head"]
        module.write_json(receipt / "attempt.json", value)
    elif fault == "known_publication":
        module.write_json(receipt / "outcome.json", {"exit": 0, "state": "native_review_observed"})
    elif fault == "wrong_definition":
        native.definition["path"] = ".github/workflows/ci.yml"
    elif fault == "success_wrong_workflow":
        native.latest["workflow_id"] = 7
    elif fault == "success_wrong_pr":
        native.latest["pull_requests"] = [{"number": NUMBER + 1}]
    elif fault == "ordinary_failure":
        cli_review.ci.side_effect = authoritative_ci_status(success=False, ids=[101])

        def child(settings, number, attempt, env, descriptors):
            cli_review.invoke(recovery=COMPOSE_BASELINE, recovery_receipt=attempt / "attempt.json", result_file=attempt / "result.json")
            return 0

        monkeypatch.setattr(module, "run_child", child)
    for _ in range(2):
        module.main(explicit_args(rig))
    cli_review.runner.assert_not_called()
    cli_review.publisher.assert_not_called()
    if fault != "ordinary_failure":
        assert not (receipt / "recovered-review").exists()


@pytest.mark.parametrize("missing", ["--expected-head", "--failed-attempt", "--once"])
def test_historical_operator_mode_requires_complete_bounded_scope(rig, missing):
    args = explicit_args(rig)
    position = args.index(missing)
    del args[position : position + (1 if missing == "--once" else 2)]
    with pytest.raises(SystemExit) as error:
        module.main(args)
    assert error.value.code == 2
    assert rig.github.list_calls == 0


def test_new_receipt_binds_failed_sibling_instead_of_already_green_primary(rig, monkeypatch):
    native = SiblingNative()
    monkeypatch.setattr(module, "GitHub", lambda *args: native.api)
    assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
    receipt = rig.state / module.REPO / str(NUMBER) / HEAD
    attempt = json.loads((receipt / "attempt.json").read_text())
    assert attempt["route"] == "native_repair"
    assert attempt["ci_run_id"] == 100
    assert attempt["failure_baseline"] == COMPOSE_BASELINE
    assert native.primary["conclusion"] == "success"


def test_new_receipt_holds_unsettled_sibling_despite_green_primary(rig, monkeypatch):
    native = SiblingNative()
    native.latest.update(status="queued", conclusion=None)
    monkeypatch.setattr(module, "GitHub", lambda *args: native.api)
    assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
    assert rig.calls == []
    assert not (rig.state / module.REPO / str(NUMBER) / HEAD).exists()


@pytest.mark.parametrize("state,submitted,published", [("PENDING", None, False), ("COMMENTED", None, False), ("COMMENTED", "2026-12-12T00:00:00Z", True)])
def test_native_pending_review_blocks_admission_but_does_not_prove_publication(state, submitted, published):
    native = SiblingNative()
    native.reviews.append({"commit_id": HEAD, "user": {"login": module.BOT, "id": 17}, "state": state, "submitted_at": submitted})
    assert native.api.reviewed(NUMBER, HEAD)
    assert native.api.reviewed(NUMBER, HEAD, published=True) is published


@pytest.mark.parametrize("cli_review", [module.REPO], indirect=True)
@pytest.mark.parametrize("change", ["ordinary_ci", "sibling_before_review", "sibling_before_model", "sibling_before_publication"])
def test_cli_rechecks_recovery_and_entire_ci_at_effect_boundaries(rig, cli_review, monkeypatch, change):
    native = SiblingNative()
    native.latest = native.run(101, 1, 8, COMPOSE, "success")
    monkeypatch.setattr(module, "GitHub", lambda *args: native.api)
    reads = []

    def ordinary(*args, **kwargs):
        reads.append(1)
        observed = authoritative_ci_status(success=change != "ordinary_ci" or len(reads) == 1, ids=[101])(*args, **kwargs)
        if change == "sibling_before_review":
            native.latest = dict(native.failed)
        return observed

    cli_review.ci.side_effect = ordinary
    if change == "sibling_before_model":
        from auto_coder import pr_processor

        worktree = pr_processor.isolated_pr_head_worktree

        def prepared(*args, **kwargs):
            native.latest = dict(native.failed)
            return worktree(*args, **kwargs)

        monkeypatch.setattr(pr_processor, "isolated_pr_head_worktree", prepared)
    if change == "sibling_before_publication":
        review = cli_review.runner.side_effect

        def reviewed(*args, **kwargs):
            result = review(*args, **kwargs)
            native.latest = dict(native.failed)
            return result

        cli_review.runner.side_effect = reviewed
    with patch("auto_coder.pr_processor._dispatch_codex_ci_failure_repair") as repair:
        cli_review.invoke(recovery=COMPOSE_BASELINE, recovery_receipt=reserved_receipt(rig, COMPOSE_BASELINE))
        cli_review.invoke(recovery=COMPOSE_BASELINE, recovery_receipt=reserved_receipt(rig, COMPOSE_BASELINE))
    assert cli_review.runner.call_count == (1 if change == "sibling_before_publication" else 0)
    cli_review.publisher.assert_not_called()
    repair.assert_not_called()


def test_uncertain_audit_record_blocks_even_without_attempt_store(rig, monkeypatch):
    from auto_coder.review_audit import EvaluationLifecycle, ExecutionMode, ReviewAuditRecord, ReviewAuditStore

    native = SiblingNative()
    native.latest = native.run(101, 1, 8, COMPOSE, "success")
    monkeypatch.setattr(module, "GitHub", lambda *args: native.api)
    receipt = historical_receipt(rig)
    record = ReviewAuditRecord(
        review_id="uncertain-independent",
        repository=module.REPO,
        target_type="pr",
        target_number=str(NUMBER),
        review_kind="pr_adversarial",
        origin="ordinary-explicit-process-issues",
        process_identity="previous",
        creation_time="2026-12-12T00:00:00Z",
        creation_sequence=1,
        reviewed_generation=HEAD,
        policy_identity="retained",
        related_issue_membership=None,
        diagnostic_execution_references=None,
        lifecycle=EvaluationLifecycle.RUNNING,
        execution_mode=ExecutionMode.UNKNOWN,
        native_verdict=None,
        native_report=None,
        source_review_id=None,
    )
    assert ReviewAuditStore().record_evaluation(record)
    assert AdversarialValidationAttemptRepository(module.REPO).latest_sequence(NUMBER, HEAD) == 0
    assert module.main(explicit_args(rig)) == 0
    assert rig.calls == []
    assert not (receipt / "recovered-review").exists()


@pytest.mark.parametrize("cli_review", [module.REPO], indirect=True)
@pytest.mark.parametrize("fault", ["missing_receipt", "changed_history", "wrong_reservation_scope", "unknown_history", "different_success"])
def test_cli_requires_unchanged_bound_supervisor_provenance(rig, cli_review, fault):
    rig.github.pulls = [pr(NUMBER)]
    rig.github.run_id = 11
    baseline = f"{HEAD}:7:10:1:.github/workflows/ci.yml"
    path = reserved_receipt(rig, baseline)
    reservation = json.loads(path.read_text())
    if fault == "missing_receipt":
        path.unlink()
    elif fault in {"changed_history", "unknown_history"}:
        original = path.parent.parent / "result.json"
        value = json.loads(original.read_text())
        if fault == "changed_history":
            value["target_reason"] = "Changed historical metadata"
        else:
            value["independent_review"]["state"] = "unknown"
        module.write_json(original, value)
        if fault == "unknown_history":
            reservation["history_digest"] = module.history_digest(path.parent.parent)
            module.write_json(path, reservation)
    else:
        reservation["head" if fault == "wrong_reservation_scope" else "ci_run_id"] = OTHER if fault == "wrong_reservation_scope" else 12
        module.write_json(path, reservation)
    cli_review.invoke(recovery=baseline, recovery_receipt=path)
    cli_review.runner.assert_not_called()
    cli_review.publisher.assert_not_called()


@pytest.mark.parametrize("phase", ["executing", "indeterminate", "publication_pending"])
def test_legacy_review_output_retains_ownership_without_recovering_its_owner(rig, phase):
    from auto_coder.local_review_repair import LocalReviewRepairRequest, LocalReviewRepairStore, local_review_repair_db_path

    request = LocalReviewRepairRequest(module.REPO, NUMBER, module.REPO, "feature", HEAD, ("review-output:legacy",), "")
    store = LocalReviewRepairStore(local_review_repair_db_path(module.REPO))
    claim = store.admit(request)
    assert store.transition(request, claim, phase)
    with store._connect() as connection:
        connection.execute("UPDATE local_review_repair_attempts SET owner_pid=2147483647 WHERE attempt_id=?", (request.attempt_id,))
    original = store.get(request)
    assert original is not None and original.phase == phase
    assert not module.independent_review_absent(NUMBER, HEAD)
    assert store.get(request) == original


@pytest.mark.parametrize("options", [["--review-after-ci-recovery", f"{HEAD}:7:10:1:.github/workflows/ci.yml"], ["--review-without-merge", "--review-after-ci-recovery", "unknown"]])
def test_recovery_capability_requires_valid_scoped_mode_before_clients(options):
    with patch("auto_coder.cli_commands_main.create_controller_client") as client:
        result = CliRunner().invoke(process_issues, options)
    assert result.exit_code == 2
    client.assert_not_called()


def repair_receipt(rig):
    receipt = rig.state / module.REPO / str(NUMBER) / HEAD
    receipt.mkdir(parents=True)
    module.write_json(receipt / "attempt.json", {"repository": module.REPO, "number": NUMBER, "head": HEAD, "state": "uncertain", "route": "native_repair", "ci_run_id": 10, "ci_attempt": 1, "failure_baseline": f"{HEAD}:7:10:1:.github/workflows/ci.yml"})
    module.write_json(receipt / "outcome.json", {"exit": 0, "state": "native_repair_evaluated"})
    module.write_json(
        receipt / "result.json",
        {
            "schema_version": 1,
            "invocation_id": "native-cli",
            "repository": module.REPO,
            "target_number": NUMBER,
            "target_type": "pr",
            "target_outcome": "deferred",
            "execution_origin": "ordinary-explicit-process-issues",
            "repair": {"disposition": "accepted_or_uncertain"},
            "independent_review": {"repository": module.REPO, "number": NUMBER, "head": HEAD, "state": "not_started"},
        },
    )
    return receipt


@pytest.mark.parametrize("historical", [False, True])
def test_auto_merge_cannot_reopen_same_head_for_ci_recovery(rig, historical):
    rig.github.pulls = [pr(NUMBER)]
    receipt = historical_receipt(rig) if historical else repair_receipt(rig)
    original = {p.name: p.read_bytes() for p in receipt.iterdir()}
    rig.github.run_id = 11
    args = explicit_args(rig) if historical else rig.args + ["--only", str(NUMBER)]
    if historical:
        with pytest.raises(SystemExit) as exc:
            module.main(args + ["--auto-merge"])
        assert exc.value.code == 2
    else:
        assert module.main(args + ["--auto-merge"]) == 0
        assert module.main(args + ["--auto-merge"]) == 0
        assert json.loads((rig.state / "status.json").read_text())["observed"][0]["state"] == "existing_receipt"
    assert rig.calls == []
    assert {p.name: p.read_bytes() for p in receipt.iterdir()} == original


@pytest.mark.parametrize("cli_review", [module.REPO], indirect=True)
@pytest.mark.parametrize("rerun", [False, True])
def test_failure_then_fresh_success_joins_supervisor_public_review_once(rig, cli_review, monkeypatch, rerun):
    state = cli_review
    rig.github.pulls = [pr(NUMBER)]
    state.data.update(html_url=pr(NUMBER)["html_url"], draft=False, merged=False)
    state.data["base"]["repo"] = {"id": 3, "full_name": module.REPO}
    rig.github.ci_conclusion = "failure"
    state.ci.side_effect = authoritative_ci_status(success=False, ids=[10])
    repairs = []

    # The existing native CI repair boundary records a delivery, not a review.
    from auto_coder.pr_repair_dispatch import PRRepairResult, RepairDisposition

    def repair(*args, **kwargs):
        repairs.append(HEAD)
        return PRRepairResult(disposition=RepairDisposition.ACCEPTED_OR_UNCERTAIN, actions=("Existing Codex correction receipt retained",))

    state.data["body"] = "Fixes #42\nhttps://chatgpt.com/codex/tasks/task_e_recovered"
    from auto_coder.cloud_run import CloudRun
    from tests.issue_execution_support import admitted_cloud_publication

    admitted_cloud_publication(
        monkeypatch, state.github, state.data, CloudRun(module.REPO, 42, 0, "codex-cloud", task_id="task_e_recovered", backend_name="codex-cloud", submission_outcome="accepted", launch_identity="ci-recovery-fixture", publication_head_repository=module.REPO, publication_head_ref="feature")
    )
    for namespace in ("adversarial_validator", "issue_context", "pr_processor"):
        monkeypatch.setattr(f"auto_coder.{namespace}.resolve_issue_oracles", state.specifications.previous)
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts

    contract = ManagedImplementationContracts(state.github).resolve_pr(module.REPO, NUMBER)
    assert contract is not None
    state.data["body"] += "\n" + contract.navigation()
    state.data["changed_files"] = 1
    state.github.get_pr_changed_files_strict.return_value = [{"filename": "obsolete.txt", "status": "removed"}]
    state.github.get_pr_changed_files.return_value = ["obsolete.txt"]
    state.github.get_pr_diff.return_value = "diff --git a/obsolete.txt b/obsolete.txt\ndeleted file mode 100644\n--- a/obsolete.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-obsolete\n"

    def child(settings, number, attempt, env, descriptors):
        reservation = json.loads((attempt / "attempt.json").read_text())
        summary = state.invoke(recovery=reservation.get("recovery_baseline"), recovery_receipt=attempt / "attempt.json" if reservation.get("recovery_baseline") else None, result_file=attempt / "result.json")
        rig.calls.append((reservation["route"], summary))
        if state.publisher.call_count:
            rig.github.reviews.add((number, HEAD))
        return 0

    monkeypatch.setattr(module, "run_child", child)
    with patch("auto_coder.pr_processor._dispatch_codex_ci_failure_repair", side_effect=repair):
        assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
        assert repairs == [HEAD], rig.calls
        state.runner.assert_not_called()
        state.publisher.assert_not_called()
        receipt = rig.state / module.REPO / str(NUMBER) / HEAD
        original = {name: (receipt / name).read_bytes() for name in ("attempt.json", "outcome.json")}
        # A reordered failure notification and old same-run green cannot reopen.
        assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
        rig.github.ci_conclusion = "success"
        state.ci.side_effect = authoritative_ci_status(success=True, ids=[11])
        assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
        assert len(rig.calls) == 1
        if rerun:
            rig.github.attempt = 2
        else:
            rig.github.run_id = 11
        assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
        assert state.runner.call_count == state.publisher.call_count == 1, json.dumps(rig.calls, indent=2)
        assert (receipt / "recovered-review/outcome.json").read_text() == '{"exit": 0, "state": "native_review_observed"}\n'
        # Reconstruct the supervisor twice, then reorder to the old failed run.
        assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
        rig.github.run_id, rig.github.attempt, rig.github.ci_conclusion = 10, 1, "failure"
        assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
        assert len(rig.calls) == 2
        assert repairs == [HEAD]
        assert {name: (receipt / name).read_bytes() for name in original} == original
        state.merge.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "unknown", "pending", "old_green", "same_run", "stale_head", "untrusted", "reviewed", "uncertain", "review_route", "malformed", "reserved", "unknown_send", "missing_result", "stale_result", "ambiguous_pr"])
def test_recovery_negative_evidence_never_launches(rig, case):
    rig.github.pulls = [pr(NUMBER)]
    receipt = repair_receipt(rig)
    rig.github.run_id = 11
    if case == "missing":
        rig.github.green = False
    elif case == "unknown":
        rig.github.ci_conclusion = None
    elif case == "pending":
        rig.github.ci_status = "queued"
    elif case == "old_green":
        rig.github.run_id = 9
    elif case == "same_run":
        rig.github.run_id = 10
    elif case == "stale_head":
        rig.github.stale = True
    elif case == "untrusted":
        rig.github.trusted_workflow = False
    elif case == "reviewed":
        rig.github.reviews.add((NUMBER, HEAD))
    elif case == "uncertain":
        module.write_json(receipt / "outcome.json", {"exit": 0, "state": "uncertain"})
    elif case == "review_route":
        value = json.loads((receipt / "attempt.json").read_text())
        value["route"] = "native_review"
        module.write_json(receipt / "attempt.json", value)
    elif case == "malformed":
        (receipt / "attempt.json").write_text("{")
    elif case == "reserved":
        (receipt / "recovered-review").mkdir()
    elif case == "missing_result":
        (receipt / "result.json").unlink()
    elif case in {"unknown_send", "stale_result"}:
        value = json.loads((receipt / "result.json").read_text())
        if case == "unknown_send":
            value["repair"]["disposition"] = "deferred"
        else:
            value["target_number"] += 1
        module.write_json(receipt / "result.json", value)
    else:
        rig.github.pulls.append(pr(NUMBER + 1))
    for _ in range(2):
        assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
    assert rig.calls == []


@pytest.mark.parametrize("cli_review", [module.REPO], indirect=True)
@pytest.mark.parametrize("case", ["attempted", "published", "unknown_publication", "native_failure", "native_missing", "ordinary_failure", "ordinary_missing", "stale"])
def test_public_recovery_entry_retains_attempt_ci_and_publication_fences(rig, cli_review, case):
    state = cli_review
    rig.github.pulls = [pr(NUMBER)]
    rig.github.run_id = 11
    if case in {"attempted", "published"}:
        attempts = AdversarialValidationAttemptRepository(module.REPO)
        attempt = attempts.start(NUMBER, HEAD)
        if case == "published":
            attempts.finish(attempt.attempt_id, "PASS")
            attempts.mark_published(attempt.attempt_id)
    elif case == "native_failure":
        rig.github.ci_conclusion = "failure"
    elif case == "native_missing":
        rig.github.green = False
    elif case == "ordinary_failure":
        state.ci.side_effect = authoritative_ci_status(success=False, ids=[11])
    elif case == "ordinary_missing":
        state.ci.side_effect = authoritative_ci_status(error="unavailable")
    elif case == "stale":
        state.data["head"]["sha"] = OTHER
    else:
        state.publisher.return_value = ReviewPublicationResult(False, "", "unknown publication", pending_receipt=True)
    with patch("auto_coder.pr_processor._dispatch_codex_ci_failure_repair") as repair:
        state.invoke(recovery=f"{HEAD}:7:10:1:.github/workflows/ci.yml", recovery_receipt=reserved_receipt(rig, f"{HEAD}:7:10:1:.github/workflows/ci.yml"))
        state.invoke(recovery=f"{HEAD}:7:10:1:.github/workflows/ci.yml", recovery_receipt=reserved_receipt(rig, f"{HEAD}:7:10:1:.github/workflows/ci.yml"))
    repair.assert_not_called()
    state.merge.assert_not_called()
    assert state.runner.call_count == (1 if case == "unknown_publication" else 0)
    assert state.publisher.call_count == (1 if case == "unknown_publication" else 0)


@pytest.mark.parametrize("change", ["head", "ci", "review"])
def test_recovered_review_rechecks_after_preflight(rig, monkeypatch, change):
    rig.github.pulls = [pr(NUMBER)]
    receipt = repair_receipt(rig)
    rig.github.run_id = 11

    def preflight(*args):
        if change == "head":
            rig.github.stale = True
        elif change == "ci":
            rig.github.ci_status = "queued"
        else:
            rig.github.reviews.add((NUMBER, HEAD))
        return {}

    monkeypatch.setattr(module, "preflight", preflight)
    assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
    assert rig.calls == []
    assert not (receipt / "recovered-review").exists()


@pytest.mark.parametrize("case", ["missing", "exception", "unpublished"])
def test_uncertain_recovery_reservation_survives_restart(rig, monkeypatch, case):
    rig.github.pulls = [pr(NUMBER)]
    receipt = repair_receipt(rig)
    rig.github.run_id = 11

    def child(*args):
        rig.calls.append(NUMBER)
        if case == "exception":
            raise OSError("child observation lost")
        if case == "unpublished":
            rig.child(*args)
            rig.calls.pop()
            rig.github.reviews.clear()
        return 0

    monkeypatch.setattr(module, "run_child", child)
    assert module.main(rig.args + ["--only", str(NUMBER)]) == (1 if case == "exception" else 0)
    assert (receipt / "recovered-review/attempt.json").is_file()
    assert module.main(rig.args + ["--only", str(NUMBER)]) == 0
    assert rig.calls == [NUMBER]


@pytest.mark.parametrize("path,associations,eligible", [(None, [NUMBER], False), (".github/workflows/other.yml", [NUMBER], False), (".github/workflows/ci.yml", [], False), (".github/workflows/ci.yml", [NUMBER, NUMBER + 1], False), (".github/workflows/ci.yml", [NUMBER], True)])
def test_native_run_requires_trusted_path_and_unambiguous_pr(path, associations, eligible):
    api = object.__new__(module.GitHub)
    run = {"id": 11, "workflow_id": 7, "run_attempt": 1, "head_sha": HEAD, "name": "CI", "event": "pull_request", "status": "completed", "conclusion": "success", "path": path, "repository": {"full_name": module.REPO}, "pull_requests": [{"number": number} for number in associations]}
    api.pages = lambda *args, **kwargs: [run]

    def get(suffix):
        if suffix == "actions/workflows/7":
            return {"id": 7, "path": ".github/workflows/ci.yml", "name": "CI", "state": "active"}
        if suffix == "actions/runs/10/attempts/1":
            return {**run, "id": 10, "conclusion": "failure"}
        return run

    api.get = get
    api.current = lambda number: pr(number)
    api.reviewed = lambda *args: False
    try:
        admitted = module.fresh_recovery(api, NUMBER, f"{HEAD}:7:10:1:.github/workflows/ci.yml") is not None
    except ValueError:
        admitted = False
    assert admitted is eligible


@pytest.mark.parametrize("cli_review", [module.REPO], indirect=True)
@pytest.mark.parametrize("verdict", ["INCONCLUSIVE", "NEEDS_FIX"])
def test_recovery_publication_emits_visible_no_repair_facts(rig, cli_review, verdict):
    from auto_coder.adversarial_validator import AdversarialValidationFinding
    from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail

    rig.github.pulls = [pr(NUMBER)]
    rig.github.run_id = 11
    review = cli_review.runner.side_effect

    def inconclusive(*args, **kwargs):
        finding = AdversarialValidationFinding(
            requirement_id="#42/REQ-001",
            violated_requirement="Preserve the controlled behavior",
            reachability="The ordinary CLI receives the controlled empty selection",
            required_behavior="Retain the selection",
            actual_behavior="The selection is discarded",
            evidence="Controlled native fixture records an empty selection",
            counterexample="Select the controlled empty case",
            anchor_path="a.py",
            anchor_line=1,
        )
        return replace(review(*args, **kwargs), result=verdict, summary="Controlled review result", findings=[finding] if verdict == "NEEDS_FIX" else [])

    cli_review.runner.side_effect = inconclusive
    with patch("auto_coder.pr_processor._dispatch_effective_correction") as correction:
        summary = cli_review.invoke(recovery=f"{HEAD}:7:10:1:.github/workflows/ci.yml", recovery_receipt=reserved_receipt(rig, f"{HEAD}:7:10:1:.github/workflows/ci.yml"))
    cli_review.runner.assert_called_once()
    cli_review.publisher.assert_called_once()
    correction.assert_not_called()
    assert summary["Status"] == "Deferred"
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", NUMBER, module.REPO)
    _assert_required_stage_visible(diagram, "adversarial validation")
    rows = [row for call in ui.table.call_args_list for row in call.kwargs.get("rows", [])]
    assert any("ci-recovered-review" in row.get("facts", "") and "merge_allowed: false" in row.get("facts", "").lower() and "repair_requested: false" in row.get("facts", "").lower() for row in rows)


def test_native_first_attempt_reservation_is_atomic_across_reconstructed_stores(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "attempts.json"

    def reserve(_):
        try:
            return AdversarialValidationAttemptRepository(module.REPO, path).start(NUMBER, HEAD, require_unattempted=True)
        except RuntimeError as exc:
            assert str(exc) == "CI recovery cannot repeat an attempted independent review"
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        attempts = [attempt for attempt in pool.map(reserve, range(8)) if attempt is not None]
    assert len(attempts) == 1
    assert attempts[0].sequence == 1
    assert AdversarialValidationAttemptRepository(module.REPO, path).latest_sequence(NUMBER, HEAD) == 1
