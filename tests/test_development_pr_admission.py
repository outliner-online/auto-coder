"""Offline production entry points for launcher-to-native revision admission."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from click.testing import CliRunner

from auto_coder import development_review_supervisor as supervisor
from auto_coder.automation_config import CandidateProcessingResult, ExplicitTargetOutcome, PRProcessingOutcome
from auto_coder.cli_commands_main import process_issues
from auto_coder.development_pr_admission import REPOSITORY, DevelopmentAdmissionRefused, DevelopmentPRAdmission, admitted_pr_read, development_pr_scope
from auto_coder.pr_processor import MergeRouteDisposition, _link_codex_cloud_pr_to_issue, _merge_pr, _reject_unsafe_codex_cloud_pr
from auto_coder.util.gh_cache import GitHubClient
from tests.test_controller_merge_permissions import merge_fixture  # noqa: F401
from tests.test_development_review_supervisor import HEAD, NATIVE_CHILD, OTHER, pr, rig  # noqa: F401
from tests.test_review_without_merge import cli_review  # noqa: F401

NUMBER = 78
URL = f"https://github.com/{REPOSITORY}/pull/{NUMBER}"
OPTIONS = ["--repo", REPOSITORY, "--only", URL, "--auto-merge", "--ignore-dependabot-prs", "--no-auto-merge-dependabot-prs", "--no-force-clean-before-checkout", "--disable-webhook", "--outliner-admitted-head", HEAD]


@pytest.fixture
def native(cli_review, monkeypatch):
    monkeypatch.setattr("auto_coder.cli_commands_main.get_repo_or_detect", lambda *a, **kw: REPOSITORY)
    data = {**cli_review.data, **pr(NUMBER)}
    data["head"]["ref"] = "feature"
    cli_review.github.get_pull_request_metadata_strict.return_value = data
    cli_review.github.get_pull_request.return_value = data
    cli_review.github.get_pr_details.side_effect = lambda value: GitHubClient.get_pr_details(None, value)
    captures = []

    def setup(engine):
        engine.open_target_observations = Mock()
        engine.invalidations = Mock()
        engine._pending_work_refusal = Mock(return_value=None)
        engine._process_single_candidate_unified_impl = Mock(return_value=CandidateProcessingResult(type="pr", number=NUMBER, outcome=PRProcessingOutcome.DEFERRED, target_outcome=ExplicitTargetOutcome.DEFERRED, target_reason="Offline dry boundary"))
        captures.append(engine)

    cli_review.engine_setup.append(setup)
    return SimpleNamespace(state=cli_review, data=data, engines=captures)


@pytest.mark.parametrize("fault", ["head", "base", "repo", "number", "url", "draft", "closed", "missing", "absent", "positive"])
def test_launcher_admission_is_not_replaced_by_child_lookup(rig, native, monkeypatch, fault):
    # Launcher observes HEAD/main through reservation; only the child sees this change.
    rig.github.pulls = [pr(NUMBER)]
    changed = copy.deepcopy(native.data)
    if fault == "head":
        changed["head"]["sha"] = OTHER
    elif fault == "base":
        changed["base"]["ref"] = "release"
    elif fault == "repo":
        changed["base"]["repo"]["full_name"] = "other/repo"
    elif fault == "number":
        changed["number"] += 1
    elif fault == "url":
        changed["html_url"] += "/files"
    elif fault == "draft":
        changed["draft"] = True
    elif fault == "closed":
        changed["state"] = "closed"
    elif fault == "missing":
        del changed["base"]

    results = []

    def run(command, **kwargs):
        assert command[command.index("--outliner-admitted-head") + 1] == HEAD
        if fault == "absent":
            request = httpx.Request("GET", URL)
            native.state.github.get_pull_request_metadata_strict.side_effect = httpx.HTTPStatusError("absent", request=request, response=httpx.Response(404, request=request))
        else:
            native.state.github.get_pull_request_metadata_strict.return_value = changed
        invocation = CliRunner().invoke(process_issues, command[command.index("process-issues") + 1 :])
        results.append(invocation)
        return SimpleNamespace(returncode=invocation.exit_code)

    monkeypatch.setattr(supervisor, "run_child", NATIVE_CHILD)
    monkeypatch.setattr(supervisor.subprocess, "run", run)
    assert supervisor.main(rig.args + ["--auto-merge"]) == 0
    assert len(results) == 1
    assert results[0].exit_code == 0, (results[0].output, results[0].exception)
    engine = native.engines[0]
    engine._check_and_handle_closed_branch.assert_not_called()
    if fault == "positive":
        engine._process_single_candidate_unified_impl.assert_called_once()
        assert engine.config.development_pr_admission == DevelopmentPRAdmission(NUMBER, HEAD)
    else:
        engine._process_single_candidate_unified_impl.assert_not_called()
        engine.open_target_observations.observe.assert_not_called()
        engine.invalidations.restore_ci_watches_for_open_lifecycle.assert_not_called()
        engine.invalidations.retire_ci_watches.assert_not_called()
        engine._pending_work_refusal.assert_not_called()
        receipt = rig.state / REPOSITORY / str(NUMBER) / HEAD / "result.json"
        assert json.loads(receipt.read_text())["target_outcome"] == "deferred"
    native.state.runner.assert_not_called()
    native.state.github.merge_pull_request.assert_not_called()
    native.state.github.close_pr.assert_not_called()
    native.state.github.close_issue.assert_not_called()


@pytest.mark.parametrize("fault", ["head", "base", "missing"])
def test_fresh_candidate_and_safety_refresh_cannot_replace_admission(native, monkeypatch, fault):
    changed = copy.deepcopy(native.data)
    if fault == "head":
        changed["head"]["sha"] = OTHER
    elif fault == "base":
        changed["base"]["ref"] = "release"
    else:
        del changed["draft"]
    native.state.github.get_pull_request_metadata_strict.side_effect = [native.data, changed]
    invocation = CliRunner().invoke(process_issues, OPTIONS)
    assert invocation.exit_code == 0, invocation.exception
    native.engines[0]._process_single_candidate_unified_impl.assert_not_called()
    config = native.engines[0].config
    responses = iter([native.data, changed])

    def read(method, url, **kwargs):
        return httpx.Response(200, json=next(responses), request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", read)
    result = _reject_unsafe_codex_cloud_pr(GitHubClient(token="offline-fixture"), REPOSITORY, native.data, config)
    assert result.metadata_error == "Development PR admission changed or scope is unavailable"
    native.state.runner.assert_not_called()
    native.state.github.close_pr.assert_not_called()


@pytest.mark.parametrize(
    "extra",
    [
        ["--repo", "other/repo"],
        ["--only", URL],
        ["--only", "78"],
        ["--only", URL.replace("/pull/", "/issues/")],
        ["--no-auto-merge"],
        ["--review-without-merge"],
        ["--retry"],
        ["--resume"],
        ["--force-clean-before-checkout"],
        ["--enable-webhook"],
        ["--no-ignore-dependabot-prs"],
        ["--auto-merge-dependabot-prs"],
        ["--outliner-admitted-head", "bad"],
    ],
)
def test_internal_option_rejects_other_authority_before_clients(extra):
    with patch("auto_coder.cli_commands_main.create_controller_client") as client, patch("auto_coder.cli_commands_main.get_llm_config") as config:
        result = CliRunner().invoke(process_issues, OPTIONS + extra)
    assert result.exit_code == 2
    client.assert_not_called()
    config.assert_not_called()


@pytest.mark.parametrize("arguments", [["--force", "process-issues"], ["process-issues", "--force"]])
def test_force_is_rejected_before_root_lock(arguments):
    from auto_coder.cli import main

    with patch("auto_coder.cli.LockManager") as lock:
        result = CliRunner().invoke(main, arguments + OPTIONS)
    assert result.exit_code == 2
    lock.assert_not_called()


@pytest.mark.parametrize("reader_name", ["get_pull_request", "get_pull_request_metadata_strict", "get_pull_request_head_sha_strict", "get_pull_request_repair_metadata_strict", "get_pull_request_routing_metadata_strict"])
def test_bound_native_reader_bypasses_cache_and_rejects_refresh_before_return(monkeypatch, reader_name):
    current = pr(NUMBER)
    current["head"].update(ref="feature", repo={"full_name": REPOSITORY})
    current["body"] = ""
    calls = []

    def read(method, url, **kwargs):
        assert method == "GET"
        calls.append(url)
        return httpx.Response(200, json=current, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", read)
    client = GitHubClient(token="offline-fixture")
    reader = getattr(client, reader_name)
    with development_pr_scope(DevelopmentPRAdmission(NUMBER, HEAD)):
        assert reader(REPOSITORY, NUMBER) is not None
        current["base"]["ref"] = "release"
        with pytest.raises(DevelopmentAdmissionRefused):
            reader(REPOSITORY, NUMBER)
        current["base"]["ref"] = "main"
        current["head"]["sha"] = OTHER
        with pytest.raises(DevelopmentAdmissionRefused):
            reader(REPOSITORY, NUMBER)
    assert len(calls) == 3
    assert admitted_pr_read(REPOSITORY, NUMBER) is False


def test_optional_projection_cannot_swallow_changed_admission(native, monkeypatch):
    changed = copy.deepcopy(native.data)
    changed["head"]["sha"] = OTHER
    calls = []

    def read(method, url, **kwargs):
        calls.append(method)
        return httpx.Response(200, json=changed, request=httpx.Request(method, url))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", read)
    before = copy.deepcopy(native.data)
    with development_pr_scope(DevelopmentPRAdmission(NUMBER, HEAD)), pytest.raises(DevelopmentAdmissionRefused):
        _link_codex_cloud_pr_to_issue(REPOSITORY, native.data, GitHubClient(token="offline-fixture"))
    assert native.data == before
    assert calls == ["GET"]


@pytest.mark.parametrize("fault", ["expected-head", "fresh-head", "base", "missing"])
def test_real_native_merge_guard_rejects_unadmitted_snapshot_before_policy(native, fault):
    # Enter the production native sender; never replace it with a fake merge.
    admission = DevelopmentPRAdmission(NUMBER, HEAD)
    from auto_coder.automation_config import AutomationConfig

    config = AutomationConfig()
    config.development_pr_admission = admission
    current = copy.deepcopy(native.data)
    expected = HEAD
    if fault == "expected-head":
        expected = OTHER
    elif fault == "fresh-head":
        current["head"]["sha"] = OTHER
    elif fault == "base":
        current["base"]["ref"] = "release"
    else:
        del current["html_url"]
    native.state.github.get_pull_request_metadata_strict.return_value = current
    disposition = MergeRouteDisposition()
    with patch("auto_coder.specification_product_merge.product_merge_policy") as policy:
        assert _merge_pr(REPOSITORY, NUMBER, {}, config, github_client=native.state.github, expected_head_sha=expected, route_disposition=disposition) is False
    policy.assert_not_called()
    assert disposition.outcome is PRProcessingOutcome.DEFERRED
    native.state.github.merge_pull_request.assert_not_called()


@pytest.mark.parametrize("change", ["head", "base", "missing", "positive"])
def test_native_final_sender_rechecks_launcher_admission_and_uses_its_sha(request, monkeypatch, change):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.merge_operation_state import MergeOperationIdentity
    from auto_coder.specification_product_merge import product_merge_policy
    from tests import test_controller_merge_permissions as fixture_module

    monkeypatch.setattr(fixture_module, "REPOSITORY", REPOSITORY)
    monkeypatch.setattr(fixture_module, "IDENTITY", MergeOperationIdentity("https://api.github.com", REPOSITORY, 7))
    fixture = request.getfixturevalue("merge_fixture")
    fixture.pr.update(pr(7))
    fixture.pr["user"] = {"login": "ordinary-author", "id": 42}
    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", lambda method, url, **kw: fixture.github(httpx.Request(method, url, headers=kw["headers"])))
    config = AutomationConfig()
    config.development_pr_admission = DevelopmentPRAdmission(7, HEAD)
    policy = product_merge_policy(fixture.client, config=config, operations=fixture.store)
    capture = policy.capture_approval
    reached = []

    def captured(*args):
        result = capture(*args)
        reached.append("policy-capture")
        # Change after the sender's initial metadata/policy checks, before PUT.
        if change == "head":
            fixture.pr["head"]["sha"] = OTHER
        elif change == "base":
            fixture.pr["base"]["ref"] = "release"
        elif change == "missing":
            del fixture.pr["draft"]
        return result

    monkeypatch.setattr(policy, "capture_approval", captured)
    monkeypatch.setattr("auto_coder.specification_product_merge.product_merge_policy", lambda *args, **kwargs: policy)
    disposition = MergeRouteDisposition()
    merged = _merge_pr(REPOSITORY, 7, {}, config, github_client=fixture.client, expected_head_sha=HEAD, route_disposition=disposition)
    assert reached == ["policy-capture"]
    if change == "positive":
        assert merged is True
        assert [r.method for r in fixture.writes] == ["PUT"]
        assert json.loads(fixture.writes[0].content) == {"sha": HEAD, "merge_method": "squash"}
    else:
        assert merged is False
        assert disposition.outcome is PRProcessingOutcome.DEFERRED
        assert fixture.writes == []
        fixture.close_issues.assert_not_called()


@pytest.mark.parametrize("cli_review", [REPOSITORY], indirect=True)
@pytest.mark.parametrize("gate", ["open", "active", "pending", "disabled", "no_spec", "limit", "unpublished"])
def test_development_cli_ordinary_review(cli_review, tmp_path, gate):
    from auto_coder.github_app_reviewer import ReviewPublicationResult
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.issue_context import IssueOracleResolution
    from tests.ci_observation_fakes import authoritative_ci_status

    state = cli_review
    state.data.update(html_url=URL, draft=False, merged=False)
    state.data["base"]["repo"] = {"full_name": REPOSITORY}
    state.github.get_pr_details.side_effect = lambda value: GitHubClient.get_pr_details(None, value)
    state.merge.side_effect = None
    state.merge.return_value = False
    if gate == "limit":
        state.engine_setup.append(lambda engine: setattr(engine.config, "MAX_ADVERSARIAL_VALIDATIONS", 0))
    if gate == "disabled":
        state.engine_setup.append(lambda engine: setattr(engine.config, "pr_adversarial_validation", False))
    if gate == "no_spec":
        state.data["body"] = "<!-- auto-coder:local-llm -->"
        state.specifications.revisions[REPOSITORY, NUMBER] = IssueOracleResolution()
    if gate == "unpublished":
        state.publisher.return_value = ReviewPublicationResult(False, "", "Publication unavailable", definitely_not_sent=True)
    slots = ImplementationSlotRepository(REPOSITORY, 2, tmp_path / "slots.json")
    owner = ImplementationOwner("pr", NUMBER)
    if gate == "active":
        execution = slots.start_execution(owner)
        assert execution
    if gate == "pending":
        state.ci.side_effect = authoritative_ci_status(success=False, in_progress=True, ids=[1])
    result = tmp_path / "result.json"
    with patch("auto_coder.automation_engine.AutomationEngine._get_implementation_slots", return_value=slots):
        invocation = CliRunner().invoke(process_issues, OPTIONS + ["--result-file", str(result)])
    assert invocation.exit_code == 0, (invocation.output, invocation.exception)
    outcome = json.loads(result.read_text())
    assert outcome["target_outcome"] == "deferred", outcome
    assert (outcome["repository"], outcome["target_number"], outcome["target_type"]) == (REPOSITORY, NUMBER, "pr")
    if gate == "open":
        assert state.runner.call_count == 1, outcome
        assert state.publisher.call_count == 1, outcome
        assert state.publisher.call_args.args[:3] == (REPOSITORY, NUMBER, HEAD)
        assert state.merge.call_count == 1, outcome
        assert state.merge.call_args.kwargs["expected_head_sha"] == HEAD
    elif gate == "unpublished":
        state.runner.assert_called_once()
        state.publisher.assert_called_once()
        state.merge.assert_not_called()
    else:
        state.runner.assert_not_called()
        state.publisher.assert_not_called()
        state.merge.assert_not_called()
        if gate in {"disabled", "no_spec", "limit"}:
            assert any("requires a verified ordinary review" in action for action in outcome["target_actions"]), outcome
        if gate == "active":
            assert slots.active_execution_ids(owner) == (execution,)
