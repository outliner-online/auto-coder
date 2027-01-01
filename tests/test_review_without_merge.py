"""Offline CLI-to-coordinator regressions for the single-PR development route."""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import click
import pytest
from click.testing import CliRunner

from auto_coder.adversarial_validator import AdversarialValidationResult, RequirementCoverageEntry, build_adversarial_validation_context, format_adversarial_validation_comment, validation_input_identity
from auto_coder.automation_config import AutomationConfig, Candidate
from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli_commands_main import process_issues
from auto_coder.github_app_reviewer import ReviewPublicationResult
from auto_coder.pr_processor import ClaimedReviewThreadGateState, _close_empty_pr, _merge_pr
from tests.ci_observation_fakes import authoritative_ci_status
from tests.fixtures.review_specification import ReviewSpecifications
from tests.test_pr_lifecycle_contract import _simulated_pr_review_worktree

REPO = "owner/repo"
NUMBER = 78
URL = f"https://github.com/{REPO}/pull/{NUMBER}"
HEAD = "a" * 40
INCIDENT = ("outliner-online/outliner", 6289, "8cd157a931065c1a841bf326e64ea0f2363718b4")


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--only", "78"],
        ["--only", URL.replace("/pull/", "/issues/")],
        ["--only", URL + "?x=1"],
        ["--only", URL + "/"],
        ["--only", "https://example.com/owner/repo/pull/78"],
        ["--only", URL, "--only", URL],
        ["--only", URL, "--auto-merge"],
        ["--only", URL, "--retry"],
        ["--only", URL, "--resume"],
        ["--only", URL, "--force-clean-before-checkout"],
        ["--only", URL, "--repo", "other/repo"],
    ],
)
def test_invalid_mode_stops_before_clients_or_target_work(arguments):
    with (
        patch("auto_coder.cli_commands_main.get_repo_or_detect", side_effect=lambda repo, **_: repo or REPO),
        patch("auto_coder.cli_commands_main.create_controller_client") as client,
        patch("auto_coder.cli_commands_main.get_llm_config") as config,
    ):
        result = CliRunner().invoke(process_issues, ["--review-without-merge", "--no-auto-merge", *arguments])
    assert result.exit_code == 2, result.output
    assert "--review-without-merge" in result.output
    client.assert_not_called()
    config.assert_not_called()


@pytest.mark.parametrize("args", [["--force", "process-issues"], ["process-issues", "--force"]])
def test_force_rejected_before_root_lock_override(args):
    from auto_coder.cli import main

    with patch("auto_coder.cli.LockManager") as lock:
        result = CliRunner().invoke(main, [*args, "--only", URL, "--no-auto-merge", "--review-without-merge"])
    assert result.exit_code == 2, result.output
    assert "cannot be combined with --force" in result.output
    lock.assert_not_called()


@pytest.fixture
def cli_review(tmp_path, monkeypatch, mock_github_client, request):
    """Keep production CLI, candidate lookup/ownership and PR coordinator joined."""
    github = mock_github_client
    target = getattr(request, "param", REPO)
    repository, number, head = target if isinstance(target, tuple) else (target, NUMBER, HEAD)
    url = f"https://github.com/{repository}/pull/{number}"
    data = {
        "number": number,
        "state": "open",
        "title": "Controlled PR",
        "body": "Fixes #42\n<!-- auto-coder:local-llm -->",
        "labels": [],
        "head": {"ref": "feature", "sha": head, "repo": {"full_name": repository, "id": 3}},
        "base": {"ref": "main", "sha": "b" * 40},
        "user": {"login": "maintainer"},
        "mergeable": True,
    }
    github.get_pull_request_metadata_strict.return_value = data
    github.get_pull_request.return_value = data
    github.get_pr_details.side_effect = lambda pr: pr
    github.get_pr_comments.return_value = []
    github.get_pr_review_threads_strict.return_value = []
    github.get_pr_reviews_strict.return_value = []
    github.get_pr_diff.return_value = "diff --git a/a.py b/a.py\n-old\n+new\n"
    github.get_pr_changed_files.return_value = ["a.py"]
    github.get_pr_changed_file_count.return_value = 1
    specifications = ReviewSpecifications(monkeypatch, tmp_path)
    specifications.adopt(repository, number, 42, "## Requirements\nREQ-001: Preserve the controlled behavior.")
    llm = MagicMock()
    llm.get_ordinary_priority_groups.return_value = [["codex"]]
    llm.resolve_backend_type.return_value = "codex"
    llm.get_active_noedit_backends.return_value = []
    engines = []
    engine_setup = []

    def engine_factory(client, config):
        engine = AutomationEngine(client, config)
        engine._check_and_handle_closed_branch = Mock(return_value=True)
        engines.append(engine)
        for setup in engine_setup:
            setup(engine)
        return engine

    def review(repository, pr_data, config, **kwargs):
        ctx = build_adversarial_validation_context(repository, pr_data, config, github, bypass_cache=True)
        return AdversarialValidationResult(
            result="PASS",
            summary="Controlled review passed",
            requirement_coverage=[RequirementCoverageEntry("#42/REQ-001", "VERIFIED", "Controlled regression")],
            review_input_context_identity=validation_input_identity(ctx),
        )

    with ExitStack() as stack:

        def substitute(name, **kwargs):
            return stack.enter_context(patch(name, **kwargs))

        for name in ("check_backend_prerequisites", "ensure_test_script_or_fail", "setup_progress_footer_logging", "start_health_monitoring"):
            substitute(f"auto_coder.cli_commands_main.{name}", return_value=None)
        substitute("auto_coder.cli_commands_main.build_backend_manager_from_config", side_effect=RuntimeError("Synthetic boundary: no provider"))
        substitute("auto_coder.cli_commands_main.get_repo_or_detect", return_value=repository)
        substitute("auto_coder.cli_commands_main.get_llm_config", return_value=llm)
        substitute("auto_coder.cli_commands_main.is_cloud_mode_enabled", return_value=False)
        substitute("auto_coder.cli_commands_main.build_models_map", return_value={})
        substitute("auto_coder.cli_commands_main.create_controller_client", return_value=github)
        substitute("auto_coder.cli_commands_main.AutomationEngine", side_effect=engine_factory)
        completion = substitute("auto_coder.cli_commands_main.print_completion_message")
        for name in ("auto_coder.label_manager.LabelManager", "auto_coder.pr_processor.LabelManager"):
            label = substitute(name)
            label.return_value.__enter__.return_value = label.return_value
        substitute("auto_coder.pr_processor._close_empty_pr", return_value=SimpleNamespace(closed=False))
        substitute("auto_coder.pr_processor._link_codex_cloud_pr_to_issue", return_value=None)
        substitute("auto_coder.pr_processor.retry_pending_stale_review_thread_rollbacks", return_value=[])
        substitute("auto_coder.pr_processor.check_github_actions_and_exit_if_in_progress", return_value=True)
        substitute("auto_coder.pr_processor._get_mergeable_state", return_value={"mergeable": True, "merge_state_status": "clean"})
        ci = substitute("auto_coder.pr_processor._check_github_actions_status", side_effect=authoritative_ci_status(success=True, ids=[1]))
        threads = substitute("auto_coder.pr_processor._get_claimed_review_thread_state", return_value=ClaimedReviewThreadGateState())
        runner = substitute("auto_coder.pr_processor.run_adversarial_validation", side_effect=review)
        publisher = substitute("auto_coder.pr_processor.publish_adversarial_review", return_value=ReviewPublicationResult(True, "APPROVE", ""))
        substitute("auto_coder.pr_processor.isolated_pr_head_worktree", side_effect=lambda *_args, **_kwargs: _simulated_pr_review_worktree(tmp_path / "review", head))
        merge = substitute("auto_coder.pr_processor._merge_pr", side_effect=AssertionError("must not merge"))

        def invoke(enabled=True, recovery=None, result_file=None, recovery_receipt=None, *, auto_merge=False, force=False):
            args = ["--repo", repository, "--only", url, "--auto-merge" if auto_merge else "--no-auto-merge"]
            if enabled:
                args.append("--review-without-merge")
            if recovery:
                args.extend(["--review-after-ci-recovery", recovery])
            if recovery_receipt:
                args.extend(["--review-recovery-receipt", str(recovery_receipt)])
            if result_file:
                args.extend(["--result-file", str(result_file)])
            if force:
                from auto_coder.cli import main

                with (
                    patch("auto_coder.auth_utils.verify_github_access", return_value=True),
                    patch("auto_coder.cli.record_startup_options"),
                    patch("auto_coder.cli.check_for_updates_and_restart"),
                ):
                    invocation = CliRunner().invoke(main, ["--force", "process-issues", *args, "--no-auto-merge-dependabot-prs", "--disable-webhook"])
            else:
                invocation = CliRunner().invoke(process_issues, args)
            assert invocation.exit_code == 0, (invocation.output, invocation.exception)
            summary = completion.call_args.args[1]
            return summary

        yield SimpleNamespace(invoke=invoke, github=github, data=data, specifications=specifications, runner=runner, publisher=publisher, merge=merge, threads=threads, ci=ci, engines=engines, engine_setup=engine_setup)


def test_cli_pass_reviews_exact_target_and_never_merges(cli_review):
    state = cli_review
    summary = state.invoke()
    assert summary["Status"] == "Deferred", summary
    state.runner.assert_called_once()
    assert any("merge prohibited by --review-without-merge" in action for action in summary["Actions Taken"]), summary
    state.merge.assert_not_called()
    state.github.merge_pull_request.assert_not_called()
    state.github.close_pr.assert_not_called()
    state.github.close_issue.assert_not_called()
    assert {call.args[:2] for call in state.github.get_pull_request_metadata_strict.call_args_list} == {(REPO, NUMBER)}


@pytest.mark.parametrize("scoped", [True, False], ids=["review-only", "ordinary"])
def test_pr_closed_after_review_only_restores_ordinary_checkout(cli_review, scoped):
    state = cli_review

    def read_pr(repository, number):
        assert (repository, number) == (REPO, NUMBER)
        return {**state.data, "state": "closed" if state.publisher.called else "open"}

    state.github.get_pull_request.side_effect = read_pr
    with patch("auto_coder.git_branch.switch_to_branch", return_value=SimpleNamespace(success=True)) as switch:
        summary = state.invoke(scoped)

    assert summary["Status"] == "Deferred", summary
    state.runner.assert_called_once()
    state.publisher.assert_called_once()
    state.merge.assert_not_called()
    if scoped:
        switch.assert_not_called()
    else:
        switch.assert_called_once_with(branch_name="main", pull_after_switch=True)


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("publication", ["missing-role", "missing-session", "retained-session"])
def test_controller_failed_ci_requires_retained_publication(cli_review, monkeypatch, tmp_path, publication):
    """Retained-only review admits the exact CI continuation with complete evidence."""
    import os
    import subprocess
    import sys

    from auto_coder import cli_commands_main as commands
    from auto_coder import development_controller, pr_processor
    from auto_coder.execution_trace import get_trace_collector
    from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
    from auto_coder.llm_backend_config import get_llm_config
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobOffer, LocalJobState, LocalJobStore
    from auto_coder.managed_implementation_contract import ManagedImplementationContracts
    from auto_coder.opensandbox_ci_repair import resolve_session_publication
    from auto_coder.opensandbox_issue import OPENSANDBOX_PROVIDER, _Broker
    from auto_coder.workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose
    from tests.ci_observation_fakes import _Actions, _Checks
    from tests.ordinary_issue_test_support import write_config
    from tests.test_controller_issue_pr_auth import RenewableProvider
    from tests.test_dashboard_observability import _mounted_detail

    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], check=True)
    monkeypatch.setattr(sys, "argv", [])
    monkeypatch.delenv("AUTO_CODER_CHANNEL", raising=False)
    monkeypatch.setenv("AUTO_CODER_DEVELOPMENT_CONTROLLER", "0")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_SOCKET", str(tmp_path / "unused.sock"))
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_BROKER_UID", "1001")
    monkeypatch.setenv("AUTO_CODER_OPENSANDBOX_IMAGE", "fixture@sha256:" + "a" * 64)
    write_config(tmp_path, '[backend]\norder = []\n\n[backend_for_noedit]\norder = ["codex"]\n', monkeypatch)
    assert get_llm_config(repo_name=REPO).get_ordinary_priority_groups() == []
    assert get_llm_config(repo_name=REPO).get_active_noedit_backends() == ["codex"]

    data = cli_review.data
    data["head"]["ref"] = "issue-42-attempt-0"
    data["base"]["repo"] = {"full_name": REPO}
    head, base, ref = data["head"]["sha"], data["base"]["sha"], data["head"]["ref"]
    contract = pr_processor.resolve_issue_oracles(cli_review.github, REPO, data).managed_contract
    assert contract is not None
    adoption = contract.adoption.adoption_id
    # Supply the adopted specification to the independent authority checks.
    monkeypatch.setattr(ManagedImplementationContracts, "resolve_pr", lambda self, repo, pr, **kw: contract if (repo, pr) == (REPO, NUMBER) else pytest.fail("unexpected PR"))

    store = LocalJobStore()
    guard = IssueDispatchGuard()
    identity = IssueAttemptIdentity(*REPO.split("/"), 42, "0")
    alias = "retained-alias"
    broker_route = _Broker.configured().route(REPO)
    assert guard.reserve(identity, CandidateHandoff(alias, OPENSANDBOX_PROVIDER)).admitted
    offer = LocalJobOffer(LocalJobKind.ISSUE_IMPLEMENTATION, REPO, 42, "0", alias, "Fixture implementation", adopted_specification_id=adoption, opensandbox_route=broker_route)
    assert store.offer_issue(offer, identity, guard)
    claim = store.claim(offer.job_id)
    assert claim is not None
    workspace = tmp_path / "retained-workspace"
    workspace.mkdir()
    assert store.bind_workspace(claim, workspace_path=workspace, source_commit=base, source_ref="main", work_branch=ref, publication_remote="origin", owner_incarnation=claim.record.upstream_incarnation, owner_generation=None)
    assert store.mark_provider_entered(claim)
    artifact = store.persist_result_artifact(claim, InvocationOutcome.COMPLETED, "ACTION_SUMMARY: Fixture implementation")
    assert artifact and store.record_result(claim, InvocationOutcome.COMPLETED, artifact.artifact_id)
    assert store.mark_downstream_pending(claim)
    for effect, evidence in (("commit", head), ("push", head), ("pr_dispatch", f"accepted:{NUMBER}"), ("pr", str(NUMBER)), ("association", str(NUMBER))):
        assert store.record_effect(claim, effect, "completed", evidence)
    if publication != "missing-session":
        assert store.record_effect(claim, "opensandbox_session", "completed", f"{NUMBER}:{head}")
    assert store.settle(claim, f"pr:{NUMBER}")

    if publication != "missing-role":
        ledger = WorkflowPrBindingRepository(REPO)
        reserved = ledger.reserve(
            target_branch="main",
            head_repository=REPO,
            head_ref=ref,
            purpose=WorkflowPrPurpose.IMPLEMENTATION,
            members=(offer.target_number,),
            publication_attempt=offer.job_id,
            specification_repository="owner/planning",
            specification_branch="main",
        )
        assert reserved.binding is not None
        confirmed = ledger.confirm(reserved.binding.binding_id, NUMBER, repository=REPO, target_branch="main", head_repository=REPO, head_ref=ref, implementation_adoption=adoption)
        assert confirmed.disposition is WorkflowBindingDisposition.CONFIRMED

    monkeypatch.setattr("auto_coder.github_controller_auth.select_controller_auth", lambda repo, **kwargs: RenewableProvider())
    monkeypatch.setattr(pr_processor, "get_detailed_checks_from_history", Mock(return_value=SimpleNamespace(failed_checks=[])))
    cli_review.ci.side_effect = authoritative_ci_status(success=False, ids=[1])
    api = SimpleNamespace(checks=_Checks("completed", "failure", 1, False), actions=_Actions())
    monkeypatch.setattr("auto_coder.ci_repair_authority.get_ghapi_client", lambda *_args, **_kwargs: api)
    collector = get_trace_collector()
    collector.clear()
    # Stop at the existing runner boundary after production admission.
    with (
        patch.object(AutomationEngine, "_complete_explicit_local_pr_repair", autospec=True) as wake,
        patch.object(commands, "get_llm_config", get_llm_config),
        patch.object(commands, "check_backend_prerequisites") as prerequisites,
        patch.object(commands, "ensure_test_script_or_fail") as test_script,
        patch.object(commands, "build_backend_manager_from_config") as ordinary_manager,
        patch.object(commands, "build_message_backend_manager") as noedit_manager,
        patch.object(pr_processor, "_checkout_pr_branch") as checkout,
    ):
        result = development_controller._dispatch(REPO, os.getuid(), b"review-pr 78\n")
    assert result == dict(repository=REPO, action="review-pr", pr=NUMBER, outcome="deferred")
    prerequisites.assert_not_called()
    test_script.assert_not_called()
    ordinary_manager.assert_not_called()
    noedit_manager.assert_called_once_with(models={})
    checkout.assert_not_called()
    cli_review.runner.assert_not_called()
    cli_review.merge.assert_not_called()
    cli_review.github.merge_pull_request.assert_not_called()
    cli_review.github.close_pr.assert_not_called()
    cli_review.github.close_issue.assert_not_called()
    events = collector.get_snapshot(repository=REPO, item_type="pr", item_number=NUMBER).events
    origin = [event for event in events if event.stage_id == "pr.origin-validation"]
    delegation = [event for event in events if event.stage_id == "pr.repair-delegation"]
    repair = store.unsettled_pr_repair(REPO, NUMBER)
    if publication == "retained-session":
        assert repair is not None, [(event.stage_id, event.outcome, event.facts) for event in events]
        assert (repair.kind, repair.state, repair.backend_name, repair.adopted_specification_id, repair.opensandbox_route, repair.provider_entered) == (LocalJobKind.PR_CI_FAILURE, LocalJobState.PENDING, OPENSANDBOX_PROVIDER, adoption, broker_route, False)
        wake.assert_called_once()
        assert wake.call_args.args[1] == REPO
        assert wake.call_args.args[2].repair_result.local_handoff.job_id == repair.job_id
        admission = store.get_pr_repair_claim(repair.job_id)
        assert admission is not None
        assert (admission.head_repository, admission.head_ref, admission.head_sha, admission.base_identity, admission.failed_check_identities) == (REPO, ref, head, base, ("check:1:1",))
        source = resolve_session_publication(store, repair, github=cli_review.github, head_repository=REPO, head_ref=ref, head_sha=head, base_sha=base)
        assert (source.publication.job, source.publication.incarnation, source.head) == (offer.job_id, claim.record.execution_incarnation, head)
        assert origin == []
        assert [(event.outcome, event.facts["effect"], event.facts["admission_status"], event.facts["job_id"]) for event in delegation] == [("deferred", "local-pr-repair-admission", "admitted", repair.job_id)]
    elif publication == "missing-session":
        assert origin == []
        assert [(event.outcome, event.facts["effect"], event.facts["reason"]) for event in delegation] == [("deferred", "ci-failure-repair", "recovered synchronous authority is unavailable: Missing OpenSandbox publication evidence")]
    else:
        assert [(event.outcome, event.facts["reason"]) for event in origin] == [("deferred", "Publication provenance unavailable: Controller publication lacks a confirmed product role")]
        assert delegation == []
    if publication != "retained-session":
        wake.assert_not_called()
        assert repair is None
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", NUMBER, REPO)
    label = {"missing-role": "publication origin", "missing-session": "repair delegation", "retained-session": "local repair admission"}[publication]
    (node,) = [line for line in diagram.splitlines() if label in line]
    assert "outcome: deferred" in node
    collector.clear()


@pytest.mark.parametrize("cli_review", [INCIDENT], indirect=True)
@pytest.mark.parametrize("retained_inconclusive", [False, True])
def test_no_auto_merge_incident_runs_exact_head_review(cli_review, monkeypatch, retained_inconclusive):
    from collections import Counter

    from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
    from auto_coder.util.github_action import _check_github_actions_status

    repository, number, head = INCIDENT
    state = cli_review
    check_runs = [{"id": index, "app": {"id": 1}, "head_sha": head, "name": f"CI {index}", "status": "completed", "conclusion": "success" if index <= 72 else "skipped"} for index in range(1, 75)]
    api = SimpleNamespace(
        checks=SimpleNamespace(list_for_ref=Mock(return_value={"check_runs": check_runs})),
        actions=SimpleNamespace(list_workflow_runs_for_repo=Mock(return_value={"workflow_runs": []})),
    )
    monkeypatch.setattr("auto_coder.util.github_action.get_ghapi_client", lambda *_args, **_kwargs: api)
    state.ci.side_effect = _check_github_actions_status
    if retained_inconclusive:
        state.github.get_pr_reviews_strict.return_value = [
            {
                "id": 1,
                "commit_id": head,
                "state": "COMMENTED",
                "user": {"login": "auto-coder-reviewer[bot]"},
                "body": format_adversarial_validation_comment(AdversarialValidationResult(result="INCONCLUSIVE", summary="Prior review lacked evidence"), head),
            }
        ]
        summary = state.invoke(False)
        assert summary["Status"] == "Deferred"
        assert any("already validated as INCONCLUSIVE" in action for action in summary["Actions Taken"]), summary
        state.runner.assert_not_called()
        state.publisher.assert_not_called()

    summary = state.invoke(False, force=True)
    assert summary["Status"] == "Deferred", summary
    assert any("AUTO_MERGE=False" in action for action in summary["Actions Taken"]), summary
    if retained_inconclusive:
        assert any(f"Forcing a new adversarial-validation attempt for PR #{number} at unchanged commit {head[:8]}" in action for action in summary["Actions Taken"]), summary
    state.runner.assert_called_once()
    reviewed_repo, reviewed_pr, _ = state.runner.call_args.args
    assert (reviewed_repo, reviewed_pr["number"], reviewed_pr["head"]["sha"]) == INCIDENT
    observation = state.runner.call_args.kwargs["ci_status"].observation
    assert observation.subject.head_sha == head
    assert Counter(fact.conclusion.value for fact in observation.facts) == {"success": 72, "skipped": 2}
    state.publisher.assert_called_once()
    assert state.publisher.call_args.args[:3] == (repository, number, head)
    published = state.publisher.call_args.args[3]
    attempts = AdversarialValidationAttemptRepository(repository)
    retained = attempts.get(published.attempt_id)
    assert retained is not None
    assert (retained.head_sha, retained.status, retained.sequence) == (head, "PASS", published.attempt_sequence)
    assert attempts.latest_published_sequence(number, head) == retained.sequence
    state.merge.assert_not_called()
    state.github.merge_pull_request.assert_not_called()
    state.github.close_pr.assert_not_called()
    state.github.close_issue.assert_not_called()


def test_enabled_auto_merge_runs_review_and_reaches_merge(cli_review):
    cli_review.merge.side_effect = None
    cli_review.merge.return_value = True
    summary = cli_review.invoke(False, auto_merge=True)
    assert summary["Status"] == "Success", summary
    cli_review.runner.assert_called_once()
    cli_review.publisher.assert_called_once()
    cli_review.merge.assert_called_once()
    assert cli_review.merge.call_args.kwargs["expected_head_sha"] == HEAD


@pytest.mark.parametrize("label", ["disable-auto-merge", {"name": "disable-auto-merge"}])
@pytest.mark.parametrize("auto_merge", [False, True])
def test_disable_auto_merge_label_holds_review_and_merge(cli_review, label, auto_merge):
    cli_review.data["labels"] = [label]
    summary = cli_review.invoke(False, auto_merge=auto_merge)
    assert summary["Status"] == "Deferred", summary
    assert any("due to 'disable-auto-merge' label" in action for action in summary["Actions Taken"]), summary
    cli_review.runner.assert_not_called()
    cli_review.publisher.assert_not_called()
    cli_review.merge.assert_not_called()


def test_scoped_candidate_cannot_process_another_pr(cli_review):
    state = cli_review
    state.invoke()
    engine = state.engines[0]
    before = list(state.github.mock_calls)
    result = engine._process_single_candidate_unified(REPO, Candidate("pr", {**state.data, "number": NUMBER + 1}, 0), engine.config, explicit_only=True)
    assert result.target_outcome.value == "blocked"
    assert result.error == "Review-without-merge target mismatch"
    assert state.github.mock_calls == before
    with pytest.raises(ValueError, match="exact explicit PR"):
        engine.process_single(REPO, "pr", NUMBER + 1, explicit_only=True)


def test_scoped_coordinator_cannot_review_another_pr(cli_review):
    from auto_coder.pr_processor import PRReviewRuntime, _coordinate_pr_review

    config = AutomationConfig()
    config.AUTO_MERGE = False
    config.review_without_merge_pr_url = URL
    actions = _coordinate_pr_review(
        cli_review.github,
        REPO,
        {**cli_review.data, "number": NUMBER + 1},
        config,
        {},
        None,
        None,
        force_adversarial_validation=False,
        adversarial_validation_scheduler=None,
        adjudication_forces_revalidation=False,
        runtime=PRReviewRuntime(),
        prior_actions=[],
    )
    assert any("Review-without-merge target mismatch" in action for action in actions)
    cli_review.runner.assert_not_called()
    cli_review.publisher.assert_not_called()
    cli_review.merge.assert_not_called()


@pytest.mark.parametrize("scoped", [False, True])
def test_lowest_merge_fence_precedes_reconciliation_and_closure(scoped):
    config = AutomationConfig()
    if scoped:
        config.review_without_merge_pr_url = URL
    else:
        config.AUTO_MERGE = False
    with patch("auto_coder.specification_product_merge.product_merge_policy") as policy:
        assert _merge_pr(REPO, NUMBER, {}, config, github_client=Mock()) is False
        assert _merge_pr(REPO, NUMBER + 1, {}, config, github_client=Mock()) is False
    policy.assert_not_called()


@pytest.mark.parametrize("delivery", ["accepted", "unknown", "previously_unknown"])
def test_cli_correction_uses_guarded_owner_handoff_without_duplicate_delivery(cli_review, tmp_path, monkeypatch, delivery):
    import json

    from auto_coder.cloud_manager import CloudTaskBinding
    from auto_coder.codex_wham_client import FollowUpDeliveryOutcome
    from auto_coder.util.gh_cache import PullRequestRepairMetadata
    from tests.test_codex_cloud_pr_review_flow import _thread

    state = cli_review
    state.data["body"] = "Fixes #42\nhttps://chatgpt.com/codex/tasks/task_e_review5262"
    from auto_coder.cloud_run import CloudRun
    from tests.issue_execution_support import admitted_cloud_publication

    state.data["base"]["repo"] = {"id": 3, "full_name": REPO}
    admitted_cloud_publication(
        monkeypatch,
        state.github,
        state.data,
        CloudRun(
            REPO,
            42,
            0,
            "codex-cloud",
            task_id="task_e_review5262",
            backend_name="codex-cloud",
            submission_outcome="accepted",
            launch_identity="review-only-fixture",
            publication_head_repository=REPO,
            publication_head_ref="feature",
        ),
    )
    state.github.get_authenticated_user_login.return_value = "controller"
    state.github.get_pull_request_repair_metadata_strict.return_value = PullRequestRepairMetadata(head_ref="feature", head_sha=HEAD, base_ref="main")
    thread = _thread()
    state.threads.return_value = ClaimedReviewThreadGateState(unresolved=(thread,), blocking_unresolved=(thread,), has_blocking_unresolved=True)
    path = tmp_path / "repairs.json"
    with (
        patch("auto_coder.pr_processor.CloudManager.get_binding", return_value=CloudTaskBinding("codex-cloud", "task_e_review5262")),
        patch("auto_coder.pr_processor._cloud_review_repair_state_path", return_value=path),
        patch("auto_coder.codex_cloud_client.CodexCloudClient.send_followup", return_value=delivery == "accepted") as send,
        patch("auto_coder.codex_cloud_client.CodexCloudClient.get_followup_delivery") as receipt,
    ):
        receipt.side_effect = lambda *_: FollowUpDeliveryOutcome.INDETERMINATE if delivery == "previously_unknown" or (delivery == "unknown" and send.call_count) else FollowUpDeliveryOutcome.NOT_DELIVERED
        first = state.invoke()
        second = state.invoke()
    assert first["Status"] == second["Status"] == ("Deferred" if delivery == "accepted" else "Failed")
    assert send.call_count == (0 if delivery == "previously_unknown" else 1), (first, second)
    if delivery == "accepted":
        assert send.call_args.args[0] == "task_e_review5262"
        assert "existing pull request #78" in send.call_args.args[1]
        assert "This misses the empty-input case" in send.call_args.args[1]
        assert json.loads(path.read_text())["delivered_feedback"]
    elif delivery == "unknown":
        assert json.loads(path.read_text())["pending_feedback"]
    state.runner.assert_not_called()
    state.merge.assert_not_called()
    state.github.close_pr.assert_not_called()
    state.github.close_issue.assert_not_called()


def test_scoped_review_preserves_checkout_lock():
    from auto_coder.cli import main

    with (
        patch("auto_coder.cli.LockManager") as lock,
        patch("auto_coder.cli_commands_main.create_controller_client") as client,
    ):
        lock.return_value.is_locked.return_value = True
        lock.return_value.get_lock_info_obj.return_value = None
        result = CliRunner().invoke(main, ["process-issues", "--only", URL, "--no-auto-merge", "--review-without-merge"])
    assert result.exit_code == 1
    assert "Lock file exists" in result.output
    client.assert_not_called()


def test_scoped_review_preserves_active_execution(cli_review, tmp_path):
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository

    slots = ImplementationSlotRepository(REPO, 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", NUMBER)
    execution = slots.start_execution(owner)
    assert execution
    with patch.object(AutomationEngine, "_get_implementation_slots", return_value=slots):
        summary = cli_review.invoke()
    assert summary["Status"] == "Deferred", summary
    assert any("active execution already exists" in action for action in summary["Actions Taken"]), summary
    assert slots.active_execution_ids(owner) == (execution,)
    cli_review.runner.assert_not_called()
    cli_review.merge.assert_not_called()


@pytest.mark.parametrize("scoped", [False, True])
def test_non_merging_review_preserves_pending_worker_control(cli_review, scoped):
    from dataclasses import replace

    from tests.pr_automation_fakes import single_commit_history

    cli_review.github.get_pr_automation_history_strict.side_effect = None
    cli_review.github.get_pr_automation_history_strict.return_value = replace(single_commit_history(HEAD), pending=True)
    summary = cli_review.invoke(scoped)
    assert summary["Status"] == "Blocked", summary
    assert any("pending label" in action for action in summary["Actions Taken"])
    cli_review.runner.assert_not_called()
    cli_review.merge.assert_not_called()


@pytest.mark.parametrize("scoped", [False, True])
def test_non_merging_review_keeps_pending_ci_ineligible(cli_review, scoped):
    cli_review.ci.side_effect = authoritative_ci_status(success=False, in_progress=True, ids=[1])
    summary = cli_review.invoke(scoped)
    assert summary["Status"] == "Deferred", summary
    cli_review.runner.assert_not_called()
    cli_review.merge.assert_not_called()


@pytest.mark.parametrize("scoped", [False, True])
def test_merge_prohibition_reaches_dashboard(cli_review, scoped):
    from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail

    cli_review.invoke(scoped)
    with patch("auto_coder.dashboard.ui") as ui:
        diagram = _mounted_detail(ui, "pr", NUMBER, REPO)
    _assert_required_stage_visible(diagram, "merge gate")
    rows = [row for call in ui.table.call_args_list for row in call.kwargs.get("rows", [])]
    expected_fact = "review_without_merge: true" if scoped else "auto_merge: false"
    assert any(expected_fact in row.get("facts", "").lower() and HEAD in row.get("facts", "") for row in rows)
    assert not any("merge completion" in row.get("stage", "") for row in rows)


def test_scoped_review_holds_unsafe_and_empty_pr_closure(cli_review):
    from auto_coder.pr_automation_guard import PRAutomationRefused
    from auto_coder.pr_processor import _reject_unsafe_codex_cloud_pr

    state = cli_review
    state.invoke()
    config = state.engines[0].config
    with (
        patch("auto_coder.pr_processor._resolve_pr_safety_metadata", return_value=(state.data, None)),
        patch("auto_coder.pr_processor._is_unsafe_codex_cloud_branch", return_value=True),
    ):
        unsafe = _reject_unsafe_codex_cloud_pr(state.github, REPO, state.data, config)
    assert unsafe.closed is False
    assert "prohibited" in unsafe.metadata_error
    with (
        patch("auto_coder.pr_processor._is_empty_pr", return_value=True),
        patch("auto_coder.pr_processor._is_unsafe_codex_cloud_branch", return_value=False),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
    ):
        with pytest.raises(PRAutomationRefused, match="Empty PR closure prohibited"):
            _close_empty_pr(state.github, REPO, state.data, config)
    state.github.close_pr.assert_not_called()
    state.github.close_issue.assert_not_called()
    with patch("auto_coder.specification_product_merge.product_merge_policy") as policy:
        assert state.engines[0]._reconcile_closed_product_merge(REPO, NUMBER) is False
    policy.assert_not_called()


def test_scoped_conflict_quality_refusal_cannot_close_pr(mock_github_client):
    from auto_coder.pr_processor import PRActionList, _start_mergeability_remediation
    from auto_coder.pr_repair_dispatch import PRRepairResult, RepairDisposition

    client = mock_github_client
    client.token = "synthetic-token"
    api = Mock()
    api.pulls.get.return_value = {"base": {"ref": "main"}, "head": {"ref": "feature"}}
    client.api_for.return_value = api
    update = PRActionList()
    update.repair_result = PRRepairResult(RepairDisposition.QUALITY_REFUSED, reason="Controlled quality refusal")
    with (
        patch("auto_coder.pr_processor.GitHubClient.get_instance", return_value=client),
        patch("auto_coder.pr_processor.get_ghapi_client", return_value=api),
        patch("auto_coder.pr_processor.check_pr_repair_exhaustion", return_value=None),
        patch("auto_coder.pr_processor._admit_ordinary_cloud_conflict_handoff", return_value=None),
        patch("auto_coder.pr_processor._checkout_pr_branch", return_value=True),
        patch("auto_coder.pr_processor.BranchManager"),
        patch("auto_coder.pr_processor._update_with_base_branch", return_value=update) as repair,
    ):
        actions = _start_mergeability_remediation(NUMBER, "dirty", REPO, client, review_without_merge=True)
    repair.assert_called_once()
    assert actions.repair_result is update.repair_result
    client.close_pr.assert_not_called()
    client.close_issue.assert_not_called()


@pytest.mark.parametrize("targets,expected,count", [((), None, 0), (("42",), "42", 1), (("41", "42"), "42", 2)])
def test_parser_preserves_scalar_only_target_api(targets, expected, count):
    import inspect

    arguments = [argument for target in targets for argument in ("--only", target)]
    with process_issues.make_context("process-issues", arguments) as context:
        assert context.params["only_target"] == expected
        assert "only_targets" not in context.params
        assert context.meta["process_issues_only_count"] == count
    assert "only_target" in inspect.signature(process_issues.callback).parameters
    assert "only_targets" not in inspect.signature(process_issues.callback).parameters


def test_scalar_callback_and_help_remain_usable():
    with process_issues.make_context("process-issues", ["--only", "41", "--only", "42"]) as context:
        with patch("auto_coder.cli_commands_main.get_repo_or_detect", side_effect=RuntimeError("stopped before startup")) as detect:
            with pytest.raises(RuntimeError, match="stopped before startup"):
                process_issues.callback(**context.params)
        detect.assert_called_once_with(None, fallback_url="42")
    result = CliRunner().invoke(process_issues, ["--help"])
    assert result.exit_code == 0
    assert "--only" in result.output and "--review-without-merge" in result.output


@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary", "review-without-merge"])
@pytest.mark.parametrize("response", ["absent", "issue-number", "forbidden", "transport", "credential-denied", "wrong-number"])
def test_native_unavailable_target_preserves_scoped_bookkeeping(cli_review, tmp_path, monkeypatch, scoped, response):
    import sqlite3

    import httpx

    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.local_job_handoff import LocalJobStore
    from auto_coder.open_target_observations import OpenTarget
    from auto_coder.util.gh_cache import GitHubClient
    from tests.test_controller_issue_pr_auth import RenewableProvider

    state = cli_review
    recorded = []
    native_requests = []
    provider = RenewableProvider()
    if response == "credential-denied":
        provider.credential_for = Mock(side_effect=PermissionError("controlled credential refusal"))
    native = GitHubClient(auth_provider=provider, repository=REPO)

    def respond(request):
        native_requests.append((request.method, str(request.url)))
        assert request.headers["Authorization"].startswith("Bearer installation-")
        if response == "transport":
            raise httpx.ReadError("controlled transport unavailable", request=request)
        status = 404 if response in {"absent", "issue-number"} else 403 if response == "forbidden" else 200
        return httpx.Response(status, json={**state.data, "number": NUMBER + 1} if response == "wrong-number" else {"message": "Not Found" if status == 404 else "Forbidden"})

    def prepare(engine):
        engine.open_target_observations.observe(OpenTarget("pr", NUMBER, "Retained target"), "open")
        assert engine.invalidations.ensure_ci_watch(REPO, NUMBER, HEAD)
        slots = ImplementationSlotRepository(REPO, 2, tmp_path / "slots.json")
        assert slots.reserve(ImplementationOwner("pr", NUMBER))
        engine.implementation_slots = slots
        jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
        engine.local_job_store = jobs
        with sqlite3.connect(jobs.path) as connection:
            jobs_before = tuple(connection.iterdump())
        engine._pending_work_refusal = Mock(wraps=engine._pending_work_refusal)
        engine._schedule_pr_owner_reclamation = Mock(wraps=engine._schedule_pr_owner_reclamation)
        recorded.append((engine, engine.open_target_observations.snapshot(), engine.open_target_observations.revision(), tuple(engine.invalidations._connection.iterdump()), slots.storage_path.read_bytes(), jobs, jobs_before))

    state.engine_setup.append(prepare)
    state.github.get_pull_request_metadata_strict.side_effect = native.get_pull_request_metadata_strict
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", lambda method, url, **kwargs: transport.request(method, url, **kwargs))
        summary = state.invoke(scoped)
    assert summary["Status"] == "Failed", summary
    engine, observations, revision, queue, slots_bytes, jobs, jobs_before = recorded[0]
    missing = response in {"absent", "issue-number"}
    if scoped or not missing:
        assert engine.open_target_observations.snapshot() == observations
        assert engine.open_target_observations.revision() == revision
        assert tuple(engine.invalidations._connection.iterdump()) == queue
        engine._schedule_pr_owner_reclamation.assert_not_called()
        assert engine.implementation_slots.storage_path.read_bytes() == slots_bytes
        with sqlite3.connect(jobs.path) as connection:
            assert tuple(connection.iterdump()) == jobs_before
    else:
        assert engine.open_target_observations.snapshot()[0] == []
        assert engine.invalidations._connection.execute("SELECT active FROM ci_watches").fetchall() == [(0,)]
        engine._schedule_pr_owner_reclamation.assert_called_once_with(REPO, {"number": NUMBER})
    if scoped:
        engine._pending_work_refusal.assert_not_called()
        if missing:
            assert "absent or unavailable" in str(summary)
    else:
        engine._pending_work_refusal.assert_called_once_with(REPO)
    assert native_requests == ([] if response == "credential-denied" else [("GET", f"https://api.github.com/repos/{REPO}/pulls/{NUMBER}")] * (4 if response == "transport" else 1))
    state.github.get_item_type_strict.assert_not_called()
    state.github.get_issue.assert_not_called()
    state.runner.assert_not_called()
    state.merge.assert_not_called()


@pytest.mark.parametrize("gate", ["review", "pending-ci", "unavailable-admission"])
def test_native_identified_pr_keeps_normal_scoped_review_admission(cli_review, monkeypatch, gate):
    import httpx

    from auto_coder.util.gh_cache import GitHubClient
    from tests.test_controller_issue_pr_auth import RenewableProvider

    state = cli_review
    events = []
    native = GitHubClient(auth_provider=RenewableProvider(), repository=REPO)

    def respond(request):
        assert request.method == "GET"
        assert str(request.url) == f"https://api.github.com/repos/{REPO}/pulls/{NUMBER}"
        events.append("authenticated-pr")
        return httpx.Response(200, json=state.data)

    def prepare(engine):
        original = engine._pending_work_refusal

        def admit(repo_name):
            assert events[0] == "authenticated-pr"
            events.append("admission")
            return "controlled admission storage unavailable" if gate == "unavailable-admission" else original(repo_name)

        engine._pending_work_refusal = Mock(side_effect=admit)

    state.engine_setup.append(prepare)
    state.github.get_pull_request_metadata_strict.side_effect = native.get_pull_request_metadata_strict
    if gate == "pending-ci":
        state.ci.side_effect = authoritative_ci_status(success=False, in_progress=True, ids=[1])
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", lambda method, url, **kwargs: transport.request(method, url, **kwargs))
        summary = state.invoke()
    assert events[:2] == ["authenticated-pr", "admission"]
    state.engines[0]._pending_work_refusal.assert_called_once_with(REPO)
    if gate == "unavailable-admission":
        assert summary["Status"] == "Failed"
        assert "controlled admission storage unavailable" in str(summary)
        state.runner.assert_not_called()
    elif gate == "pending-ci":
        assert summary["Status"] == "Deferred"
        state.runner.assert_not_called()
    else:
        assert summary["Status"] == "Deferred"
        state.runner.assert_called_once()
        assert any("merge prohibited by --review-without-merge" in action for action in summary["Actions Taken"])
    state.merge.assert_not_called()
