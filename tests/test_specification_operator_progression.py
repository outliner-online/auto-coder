"""Drive the public management command through registered specification authority."""

import asyncio
import json
import multiprocessing

import httpx
import pytest
from click.testing import CliRunner

from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli import main
from auto_coder.llm_backend_config import get_active_repo_name
from auto_coder.merge_operation_state import EffectName, EffectState, MergeOperationIdentity, get_merge_operation_store
from auto_coder.planning_pr_observer import PlanningPrRoleHandoffStore
from auto_coder.specification_merge_runtime import claim_specification_progression
from auto_coder.specification_work_state import WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository
from tests.test_managed_family import FamilyNative
from tests.test_managed_specification_workflow import FamilyScenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git
from tests.test_specification_progression_isolation import independent_prs

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def invoke(*args):
    return CliRunner().invoke(main, ["management", "advance-specification", *args])


def arguments(env, *members, pr=61):
    work = WorkStateStore()
    head = env.planning.get_pull_request_metadata_strict(SPEC, pr)["head"]["sha"]
    args = ["--repo", PRODUCT, "--spec-repo", SPEC, "--pr", str(pr), "--expected-head", head]
    for issue in members:
        args.extend(["--expected-generation", f"{issue}={work.work(PRODUCT, issue).generation}"])
    return args


@pytest.fixture
def prohibit_other_progression(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("The command entered a product or broad specification path")

    for name in ("start_automation", "process_single", "_registered_planning_bindings", "_discover_changed_submissions", "_advance_managed_specifications", "_reconcile_managed_families", "_reconcile_terminal_specification_cleanup"):
        monkeypatch.setattr(AutomationEngine, name, unexpected)


def test_operator_adopts_one_group_while_an_unrelated_registered_pr_stays_held(tmp_path, monkeypatch, prohibit_other_progression):
    env = FamilyScenario(tmp_path, monkeypatch, (17, 19), {19: (17,)})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    other = FamilyNative(PAIR, 29, (), {})
    for name in ("issues", "children", "parents", "dependencies"):
        getattr(env.github, name).update(getattr(other, name))
    submitted = CliRunner().invoke(main, ["management", "submit-work", "--repo", PRODUCT, "--issue", "29", "--request-id", "other-family"])
    assert submitted.exit_code == 0, submitted.output
    assert json.loads(submitted.output)["groups"][0]["specification_pr"] == 62
    work = WorkStateStore()
    held = work.work(PRODUCT, 29)
    assert held.hold and held.adopted is None
    other_operation = work.specification(held.hold)
    assert other_operation.ticket is None
    env.github.offline.add(29)
    env.github.reads.clear()
    env.prompts.clear()

    original = env.planning.get_pull_request_metadata_strict

    def metadata(repository, number):
        assert number == 61
        return original(repository, number)

    monkeypatch.setattr(env.planning, "get_pull_request_metadata_strict", metadata)
    answer = env.answer

    def review_in_product_context(prompt):
        assert get_active_repo_name() == PRODUCT
        return answer(prompt)

    monkeypatch.setattr(env, "answer", review_in_product_context)
    args = arguments(env, 19, 17)
    result = invoke(*args)
    assert result.exit_code == 0, (result.output, result.exception)
    data = json.loads(result.output)
    head = args[args.index("--expected-head") + 1]
    commit = git(env.s, "rev-parse", "planned")
    assert data == {"status": "adopted", "repository": PRODUCT, "specification_repository": SPEC, "pr": 61, "head": head, "members": [17, 19], "reason": "Verified Controller App merge", "adopted_commit": commit}
    assert env.sends == [head]
    assert [p["operation"] for p in env.prompts] == ["review"]
    assert len(env.planning.reviewer.history) == 1
    for issue in (17, 19):
        state = work.work(PRODUCT, issue)
        assert (state.adopted.commit, state.adopted.path, state.hold, state.reservation, state.terminal) == (commit, f"changes/{issue}.md", None, None, None)
        assert env.github.issues[issue]["state"] == "open"
    assert 29 not in env.github.reads
    assert work.work(PRODUCT, 29) == held
    assert work.specification(held.hold) == other_operation
    assert env.planning.pulls[62]["state"] == "open"
    assert not PlanningPrRoleHandoffStore(PRODUCT).pending_for_role("specification")

    replay = invoke(*args)
    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.output) == {**data, "status": "already-adopted"}
    assert env.sends == [head] and len(env.prompts) == len(env.planning.reviewer.history) == 1
    assert invoke(*arguments(env, 17, 19)).exit_code == 1  # Post-adoption generations are a different request.


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"--pr": "999"}, "No matching registered specification PR"),
        ({"--repo": "owner/other"}, "No matching registered specification PR"),
        ({"--spec-repo": "owner/other"}, "No matching registered specification PR"),
        ({"--expected-generation": "19=1"}, "must name every registered specification member"),
        ({"--expected-generation": "7=999"}, "expected generation and specification hold"),
        ({"--expected-head": "a" * 40}, "selected specification PR head changed"),
    ],
)
def test_operator_rejects_unqualified_or_stale_request(tmp_path, monkeypatch, prohibit_other_progression, changes, message):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    work = WorkStateStore()
    before = work.work(PRODUCT, 7)
    operation = work.specification(before.hold)
    args = arguments(env, 7)
    for option, value in changes.items():
        args[args.index(option) + 1] = value
    if "--expected-head" not in changes:
        monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", lambda *args: pytest.fail("Invalid local request acquired a client"))
    else:
        monkeypatch.setattr(env.planning, "get_pr_reviews_strict", lambda *args, **kwargs: pytest.fail("A stale head should stop at the initial native PR read"))
    env.prompts.clear()
    outcome = invoke(*args)
    assert outcome.exit_code == 1 and message in outcome.output
    assert work.work(PRODUCT, 7) == before and work.specification(before.hold) == operation
    assert env.prompts == env.sends == env.planning.reviewer.history == []
    assert not PlanningPrRoleHandoffStore(PRODUCT).pending_for_role("specification")


@pytest.mark.parametrize(
    "extra, message",
    [
        (["--repo", "../repo"], "expected a canonical OWNER/REPO"),
        (["--spec-repo", PRODUCT], "expected a distinct specification repository"),
        (["--pr", "0"], "not in the range"),
        (["--expected-head", "abc"], "full 40-character Git commit SHA"),
        (["--expected-generation", "7=2"], "each Issue must be supplied once"),
        (["--expected-generation", "7=0"], "expected positive ISSUE=GENERATION"),
        (["--force"], "cannot be combined with --force"),
    ],
)
def test_direct_cli_validates_arguments_before_progression(monkeypatch, extra, message):
    monkeypatch.setattr("auto_coder.specification_operator_progression.advance_registered_specification", lambda *args: pytest.fail("Invalid syntax reached progression"))
    outcome = invoke("--repo", PRODUCT, "--spec-repo", SPEC, "--pr", "61", "--expected-head", "a" * 40, "--expected-generation", "7=2", *extra)
    assert outcome.exit_code == 2 and message in outcome.output


def test_operator_defers_when_the_native_pr_is_already_being_progressed(tmp_path, monkeypatch, prohibit_other_progression):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    binding = WorkflowPrBindingRepository(SPEC).get_by_pr(61).binding
    args = arguments(env, 7)
    env.prompts.clear()
    with claim_specification_progression(binding) as claimed:
        assert claimed
        result = invoke(*args)
        assert result.exit_code == 3
        assert json.loads(result.output)["reason"] == "Another progression is active for the selected specification PR"
        assert env.prompts == env.sends == env.planning.reviewer.history == []
    assert invoke(*args).exit_code == 0


def test_operator_refuses_a_head_that_changes_during_independent_review(tmp_path, monkeypatch, prohibit_other_progression):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    args = arguments(env, 7)
    before = WorkStateStore().work(PRODUCT, 7)
    answer = env.answer
    env.prompts.clear()

    def changed_head(prompt):
        response = answer(prompt)
        current = env.planning.get_pull_request_metadata_strict(SPEC, 61)["head"]
        new_commit = git(env.s, "commit-tree", current["sha"] + "^{tree}", "-p", current["sha"], data="Update during review")
        git(env.s, "update-ref", "refs/heads/" + current["ref"], new_commit, current["sha"])
        return response

    monkeypatch.setattr(env, "answer", changed_head)
    result = invoke(*args)
    assert result.exit_code == 1 and "selected specification PR head changed" in result.output
    assert [p["operation"] for p in env.prompts] == ["review"]
    assert env.sends == env.planning.reviewer.history == []
    assert WorkStateStore().work(PRODUCT, 7) == before


def test_operator_reports_blocked_review_and_reuses_its_durable_result(tmp_path, monkeypatch, prohibit_other_progression):
    env = FamilyScenario(tmp_path, monkeypatch, (17, 19), {19: (17,)})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    args = arguments(env, 17, 19)
    answer = env.answer
    env.prompts.clear()

    def blocked(prompt):
        response = json.loads(answer(prompt))
        response["family_review"]["dependencies"] = "blocked"
        return json.dumps({**response, "status": "blocked", "findings": ["A required dependency is missing from the member contract."]})

    monkeypatch.setattr(env, "answer", blocked)
    for _ in range(2):
        result = invoke(*args)
        assert result.exit_code == 3, (result.output, result.exception)
        data = json.loads(result.output)
        assert (data["status"], data["reason"], data["adopted_commit"]) == ("blocked", "A required dependency is missing from the member contract.", "")
    assert env.sends == [] and len(env.prompts) == len(env.planning.reviewer.history) == 1
    assert all(WorkStateStore().work(PRODUCT, issue).adopted is None for issue in (17, 19))


def test_operator_retains_possible_delivery_without_resending_or_adopting(tmp_path, monkeypatch, prohibit_other_progression):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    work = WorkStateStore()
    before = work.work(PRODUCT, 7)
    args = arguments(env, 7)

    def lost_response(request):
        env.merge(request)
        raise httpx.ReadTimeout("Controller response lost", request=request)

    transport = httpx.Client(transport=httpx.MockTransport(lost_response))
    monkeypatch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: transport)
    env.prompts.clear()
    first = invoke(*args)
    assert first.exit_code == 3, (first.output, first.exception)
    assert json.loads(first.output)["status"] == "pending"
    assert env.planning.pulls[61]["merged"] is True
    possible = work.possible_spec_merge(before.hold)
    assert possible and possible.head_sha == args[args.index("--expected-head") + 1]
    second = invoke(*args)
    assert second.exit_code == 3
    data = json.loads(second.output)
    assert (data["status"], data["reason"], data["adopted_commit"]) == ("pending", "Awaiting correlated Controller merge response evidence for this attempt", "")
    assert work.possible_spec_merge(before.hold) == possible and work.work(PRODUCT, 7) == before
    assert env.sends == [possible.head_sha]
    assert len(env.prompts) == len(env.planning.reviewer.history) == 1


@pytest.mark.parametrize(("competitor", "same_family"), [("operator", False), ("periodic", False), ("operator", True)])
def test_distinct_prs_share_destination_claim_across_controller_processes(tmp_path, monkeypatch, competitor, same_family):
    if same_family:
        env = FamilyScenario(tmp_path, monkeypatch, (17, 19), {19: (17,)})
        assert [group["specification_pr"] for group in env.submit("17", "19")["groups"]] == [61, 62]
        issues = (17, 19)
    else:
        env = independent_prs(tmp_path, monkeypatch)
        issues = (7, 29)
    first, second = arguments(env, issues[0]), arguments(env, issues[1], pr=62)
    work = WorkStateStore()
    first_binding, second_binding = (work.work(PRODUCT, issue).hold for issue in issues)
    context = multiprocessing.get_context("fork")
    sending, release = context.Event(), context.Event()
    result_reader, result_writer = context.Pipe(duplex=False)

    def progress_first():
        def send(request):
            assert request.url.path.endswith("/pulls/61/merge")
            sending.set()
            assert release.wait(15)
            raise httpx.ReadTimeout("Controller response lost", request=request)

        with pytest.MonkeyPatch.context() as patch, httpx.Client(transport=httpx.MockTransport(send)) as client:
            patch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "separate-runtime"))
            patch.setattr("auto_coder.util.gh_cache.get_caching_client", lambda: client)
            result = invoke(*first)
            result_writer.send((result.exit_code, result.output))

    process = context.Process(target=progress_first)
    process.start()
    result_writer.close()
    try:
        assert sending.wait(12)
        assert work.possible_spec_merge(first_binding) is not None
        if competitor == "operator":
            report = invoke(*second)
            assert report.exit_code == 3, report.output
            expected = "Another progression is active for this specification family" if same_family else "Specification PR #61 has an unsettled merge on the destination branch"
            assert json.loads(report.output)["reason"] == expected
        else:
            asyncio.run(env.engine._progress_registered_planning_prs(PRODUCT))
        native = get_merge_operation_store().get(MergeOperationIdentity("https://api.github.com", SPEC, 62))
        if same_family:
            assert native is None and env.planning.reviewer.history == []
        else:
            assert native.effect(EffectName.MERGE).state is EffectState.CONFIRMED_UNSENT
        assert env.sends == [] and work.possible_spec_merge(second_binding) is None
    finally:
        release.set()
        process.join(12)
        if process.is_alive():
            process.terminate()
            process.join(5)
    assert process.exitcode == 0 and result_reader.poll(2)
    code, output = result_reader.recv()
    result_reader.close()
    assert code == 3 and json.loads(output)["status"] == "pending"
    assert work.possible_spec_merge(first_binding) is not None
    # The native send is still uncertain after the process and all file locks exit.
    replay = invoke(*second)
    assert replay.exit_code == 3, replay.output
    assert json.loads(replay.output)["reason"] == "Specification PR #61 has an unsettled merge on the destination branch"
    assert env.sends == [] and work.possible_spec_merge(second_binding) is None


def test_stale_destination_tip_after_final_checks_prevents_native_send(tmp_path, monkeypatch, prohibit_other_progression):
    env = FamilyScenario(tmp_path, monkeypatch, (), {})
    assert env.submit()["groups"][0]["specification_pr"] == 61
    args = arguments(env, 7)
    work = WorkStateStore()
    binding = work.work(PRODUCT, 7).hold
    claim = WorkStateStore.claim_spec_merge

    def move_base_before_claim(*args):
        moved = git(env.s, "commit-tree", env.spec_base + "^{tree}", "-p", env.spec_base, data="Another PR integrated after review")
        git(env.s, "update-ref", "refs/heads/planned", moved, env.spec_base)
        return claim(*args)

    monkeypatch.setattr(WorkStateStore, "claim_spec_merge", move_base_before_claim)
    result = invoke(*args)
    assert result.exit_code == 3, result.output
    assert json.loads(result.output)["reason"] == "The specification head or destination branch changed before the native send"
    assert env.sends == []
    native = get_merge_operation_store().get(MergeOperationIdentity("https://api.github.com", SPEC, 61))
    assert native.effect(EffectName.MERGE).state is EffectState.CONFIRMED_UNSENT
    assert work.possible_spec_merge(binding) is not None

    replay = invoke(*args)
    assert replay.exit_code == 3
    assert json.loads(replay.output)["reason"] == "The specification merge was definitively unsent or rejected"
    assert work.possible_spec_merge(binding) is None and work.work(PRODUCT, 7).adopted is None
    assert env.sends == [] and [prompt["operation"] for prompt in env.prompts] == ["draft", "review"]
