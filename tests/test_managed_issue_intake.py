"""Ordinary discovery, restart and resubmission across the specification cutover."""

import json
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone

import pytest

from auto_coder.automation_config import Candidate
from auto_coder.automation_engine import AutomationEngine
from auto_coder.managed_issue_intake import ManagedIssueIntake
from auto_coder.specification_adoption import SpecificationAdoptionService
from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_specification_workflow import PAIR, PRODUCT, SPEC, FamilyScenario, git

pytestmark = pytest.mark.usefixtures("_use_real_commands")

ACTIVATION = datetime(2026, 11, 2, tzinfo=timezone.utc)
OLD = "2026-11-01T00:00:00Z"
NEW = "2026-11-03T09:00:00Z"


def installation(tmp_path, monkeypatch, children=()):
    env = FamilyScenario(tmp_path, monkeypatch, children, {})
    ManagedIssueIntake().activate(PRODUCT, since=ACTIVATION)
    for raw in env.github.issues.values():
        raw.update(created_at=OLD, updated_at=OLD, labels=[])
    env.events = []
    monkeypatch.setattr(env.github, "get_issue_timeline_strict", lambda _repo, number: deepcopy(env.events) if number == 7 else [], raising=False)
    return env


def label(env, name="review-ready", *, who=7001, at=NEW, number=1):
    root = env.github.issues[7]
    root.update(labels=[{"name": name}], updated_at=at)
    env.events.append({"event": "labeled", "id": number, "actor": {"id": who, "type": "User"}, "created_at": at, "label": {"name": name}})


def run(env):
    return env.engine._process_single_candidate_unified(PRODUCT, Candidate("issue", dict(env.github.issues[7]), 0), env.config)


def test_default_worker_submits_new_untouched_owner_intent_and_recovers_without_republishing(tmp_path, monkeypatch):
    env = installation(tmp_path, monkeypatch)
    env.github.issues[7].update(created_at=NEW, updated_at=NEW)
    original = deepcopy(env.github.issues)
    result = run(env)
    assert not result.success
    assert "adoption" in result.target_reason, result
    plan = env.workflow.plans.by_root(PRODUCT, 7)
    assert plan and plan.member_numbers == (7,)
    op = WorkStateStore().specification_for_attempt(plan.pair, plan.group_attempt((7,)))
    assert op.binding.pr_number == 61 and op.state == "registered"
    assert not WorkStateStore().work(PRODUCT, 7).adopted
    env.engine = AutomationEngine(env.github, env.config)
    run(env)
    assert len(env.planning.pulls) == 1 and env.github.issues == original
    assert git(env.p, "rev-parse", "main") == env.product_head


@pytest.mark.parametrize("name", ["review-ready", "implementation-ready"])
def test_resubmitted_legacy_parent_fixes_all_direct_objectives_without_child_labels(tmp_path, monkeypatch, name):
    env = installation(tmp_path, monkeypatch, (17, 19))
    root = env.github.issues[7]
    root["body"] += "\n## Requirements\nREQ-001: Obsolete body requirement\n"
    label(env, name, at=OLD)
    historic = deepcopy(env.github.issues)
    assert run(env).target_outcome.value == "deferred"
    assert env.github.issues == historic and not env.prompts
    label(env, name, number=2)
    gate = env.engine.observe_managed_issue(PRODUCT, 7)
    assert gate.status == "tracking", gate
    plan = env.workflow.plans.for_issue(PRODUCT, 19)
    assert plan.groups == ((17, 19),) and plan.root.issue == 7
    assert not WorkStateStore().work(PRODUCT, 7).generation
    assert not root["body"] in str(env.prompts)
    root["body"] = root["body"].replace("Obsolete body requirement", "Another old requirement")
    env.engine = AutomationEngine(env.github, env.config)
    assert env.engine.observe_managed_issue(PRODUCT, 7).plan_id == plan.plan_id
    assert env.workflow.plans.by_root(PRODUCT, 7) == plan


@pytest.mark.parametrize("invalid", ["foreign", "readded", "stale-member", "bot", "old", "absent-event", "late-edge"])
def test_queued_review_or_unattributable_submission_preserves_history(tmp_path, monkeypatch, invalid):
    env = installation(tmp_path, monkeypatch, (17,))
    label(env, who=99 if invalid == "foreign" else 7001, at=OLD if invalid == "old" else NEW)
    if invalid == "readded":
        label(env, who=99, number=3)
    elif invalid == "stale-member":
        env.github.issues[17]["updated_at"] = "2026-11-04T00:00:00Z"
    elif invalid == "bot":
        env.events[0]["actor"]["type"] = "Bot"
    elif invalid == "late-edge":
        env.events.append({"event": "sub_issue_added", "id": 3, "created_at": "2026-11-04T00:00:00Z"})
    elif invalid == "absent-event":
        env.events.clear()
    original = deepcopy(env.github.issues)
    result = run(env)
    assert not result.success and result.target_reason
    assert env.github.issues == original
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts and not env.sends


@pytest.mark.asyncio
async def test_worker_replays_original_group_after_pair_deferral_and_reviews_title_only_boundary(tmp_path, monkeypatch):
    env = installation(tmp_path, monkeypatch, (17, 19))
    label(env)
    env.github.issues[17]["title"] = "Leave unrelated processes running during cleanup"
    env.github.issues[17]["body"] += "\r\n## Notes\r\nExact @owner text  \r\n"
    original = deepcopy(env.github.issues)
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", None)
    first = env.engine.observe_managed_issue(PRODUCT, 7)
    assert first.status == "deferred" and "specification" in first.reason.lower()
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts

    for number in (7, 17, 19):
        raw = env.github.issues[number]
        raw.update(title=f"Edited title {number}", body=raw["body"] + "\n## Notes\nLater edits", updated_at="2026-11-03T09:01:00Z")
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", SPEC)
    env.engine = AutomationEngine(env.github, env.config)
    default_answer = env.answer
    boundary = "Leave unrelated processes running."
    drafted_documents = {}

    def answer(prompt):
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        if data["operation"] == "repair":
            env.prompts.append(data)
            assert data["findings"] == ["The title-only boundary for unrelated processes is missing."]
            documents = deepcopy(drafted_documents)
            documents["17"]["requirements"][0]["text"] += " " + boundary
            return json.dumps(dict(status="written", documents=documents, findings=[], choices=[], source_evidence=[{"path": "README.md", "start_line": 1, "end_line": 1}]))
        result = json.loads(default_answer(prompt))
        if data["operation"] == "draft":
            drafted_documents.update(result["documents"])
        elif data["operation"] == "review":
            first_member = data["original_submitted_issues"][0]
            if "Leave unrelated processes" in first_member["title"] and boundary not in data["documents"]["17"]:
                result.update(status="repair", findings=["The title-only boundary for unrelated processes is missing."])
        return json.dumps(result)

    env.answer = answer
    gate = env.engine.observe_managed_issue(PRODUCT, 7)
    assert gate.status == "tracking", gate
    plan = env.workflow.plans.by_root(PRODUCT, 7)
    expected = [asdict(plan.member(n).submission) for n in (17, 19)]
    assert [(source["issue_number"], source["native_issue_id"], source["title"], source["body"]) for source in expected] == [(n, original[n]["id"], original[n]["title"], original[n]["body"]) for n in (17, 19)]
    assert all(plan.request_id in source["source_identity"] and source["source_identity"].endswith(original[source["issue_number"]]["updated_at"]) for source in expected)
    assert (plan.root.submission.title, plan.root.submission.body) == (original[7]["title"], original[7]["body"])
    service = env.candidates(env.github, PAIR)

    async def review():
        await env.engine._reconcile_registered_planning_prs(PRODUCT)
        (observation,) = env.engine.current_planning_pr_observations(PRODUCT, "specification")
        return await service.assess(env.engine, observation)

    repaired = await review()
    assert repaired.status == "repaired", repaired
    ready = await review()
    assert ready.status == "ready", ready
    assert [p["operation"] for p in env.prompts] == ["draft", "review", "repair", "review"]
    assert all(p["original_submitted_issues"] == expected for p in env.prompts)
    assert env.prompts[1]["candidate_head"] == env.prompts[2]["candidate_head"] != ready.ticket.identity.head_sha
    assert env.engine.observe_managed_issue(PRODUCT, 7).plan_id == plan.plan_id
    assert len(env.planning.pulls) == 1 and not env.sends

    # Dispose of the pending operation through its supported withdrawal path,
    # then submit the replacement against the exact previous plan.
    assert SpecificationAdoptionService(service, env.workflow.work).withdraw(ready.binding.binding_id, "Owner withdrew pending specification A").status == "withdrawn"
    env.planning.pulls[61]["state"] = "closed"
    monkeypatch.setattr(env.planning, "get_pr_reviews_strict", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(env.planning, "get_pr_comments_strict", lambda *_: [])
    monkeypatch.setattr(env.planning, "get_pr_review_threads_strict", lambda *_: [])
    replacement = env.workflow.submit(PRODUCT, 7, "replacement-b", expected_plan_id=plan.plan_id, capture_submission=True)
    assert replacement.groups[0].status == "submitted", replacement
    b = env.workflow.plans.by_root(PRODUCT, 7)
    assert [b.member(n).objective for n in (17, 19)] == [plan.member(n).objective for n in (17, 19)]
    replacement_sources = [asdict(b.member(n).submission) for n in (17, 19)]
    assert replacement_sources != expected
    assert env.prompts[-1]["original_submitted_issues"] == replacement_sources
    branch = env.planning.pulls[62]["head"]["ref"]
    git(env.s, "update-ref", "refs/heads/" + branch, ready.ticket.identity.head_sha)
    count = len(env.prompts)
    reviewed_b = await review()
    assert reviewed_b.status == "ready", reviewed_b
    assert reviewed_b.ticket.identity.head_sha == ready.ticket.identity.head_sha
    assert reviewed_b.ticket.identity.submitted_issues_digest != ready.ticket.identity.submitted_issues_digest
    assert not await service.ready_for_adoption(env.engine, ready.ticket)
    assert len(env.prompts) == count + 1 and env.prompts[-1]["original_submitted_issues"] == replacement_sources


@pytest.mark.parametrize("change", ["revoked", "foreign-actor", "new-event", "objective", "topology", "member-removed", "closed-reopened"])
def test_pinned_native_intake_requires_the_current_authority_and_graph(tmp_path, monkeypatch, change):
    env = installation(tmp_path, monkeypatch, (17,))
    label(env)
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", None)
    assert env.engine.observe_managed_issue(PRODUCT, 7).status == "deferred"
    env.github.issues[7]["updated_at"] = "2026-11-03T09:02:00Z"
    if change == "revoked":
        env.github.issues[7]["labels"] = []
    elif change in {"foreign-actor", "new-event"}:
        label(env, who=99 if change == "foreign-actor" else 7001, at="2026-11-03T09:01:00Z", number=2)
        env.github.issues[7]["updated_at"] = "2026-11-03T09:02:00Z"
    elif change == "objective":
        env.github.issues[17]["body"] = env.github.issues[17]["body"].replace("Deliver", "Replace")
    elif change == "topology":
        env.events.append({"event": "sub_issue_added", "created_at": "2026-11-03T09:01:00Z"})
    elif change == "closed-reopened":
        env.events.extend(
            {"event": event, "id": event_id, "actor": {"id": 99, "type": "User"}, "created_at": timestamp}
            for event, event_id, timestamp in [
                ("closed", 2, "2026-11-03T09:01:00Z"),
                ("reopened", 3, "2026-11-03T09:02:00Z"),
            ]
        )
    else:
        env.github.children[7] = ()
        env.github.parents[17] = None
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", SPEC)
    env.engine = AutomationEngine(env.github, env.config)
    assert env.engine.observe_managed_issue(PRODUCT, 7).status == "deferred"
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts
    if change == "closed-reopened":
        # A different supported label is a new owner submission after reopening.
        label(env, "implementation-ready", at="2026-11-03T09:03:00Z", number=4)
        env.github.issues[7]["labels"].append({"name": "review-ready"})
        env.github.issues[17].update(title="Fresh owner submission", updated_at="2026-11-03T09:03:00Z")
        accepted = env.engine.observe_managed_issue(PRODUCT, 7)
        assert accepted.status == "tracking", accepted
        assert [prompt["operation"] for prompt in env.prompts] == ["draft"]
        (source,) = env.prompts[0]["original_submitted_issues"]
        assert source["title"] == "Fresh owner submission"
        assert source["source_identity"].endswith(":updated-at=2026-11-03T09:03:00Z")
        accepted_plan = env.workflow.plans.by_root(PRODUCT, 7)
        env.events.extend(
            [
                {"event": "closed", "id": 5, "created_at": "2026-11-03T09:04:00Z"},
                {"event": "reopened", "id": 6, "created_at": "2026-11-03T09:05:00Z"},
            ]
        )
        env.github.issues[7]["updated_at"] = "2026-11-03T09:05:00Z"
        assert env.engine.observe_managed_issue(PRODUCT, 7).plan_id == accepted.plan_id
        assert env.workflow.plans.by_root(PRODUCT, 7) == accepted_plan
        assert len(env.prompts) == len(env.planning.pulls) == 1


def test_opened_event_recovers_only_its_own_retained_issue_text(tmp_path, monkeypatch):
    env = installation(tmp_path, monkeypatch)
    raw = env.github.issues[7]
    raw.update(created_at=NEW, updated_at=NEW, title="Original title")
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", None)
    assert env.engine.observe_managed_issue(PRODUCT, 7).status == "deferred"
    raw.update(title="Later title", updated_at="2026-11-03T09:01:00Z")
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", SPEC)
    env.engine = AutomationEngine(env.github, env.config)
    result = env.engine.observe_managed_issue(PRODUCT, 7)
    assert result.status == "waiting", result
    assert env.prompts[0]["original_submitted_issues"][0]["title"] == "Original title"
    assert len(env.planning.pulls) == 1


def test_signed_label_delivery_and_restart_use_the_same_owner_event_as_discovery(tmp_path, monkeypatch):
    from auto_coder.webhook_server import create_app
    from tests.objective_submission_fakes import post_webhook

    env = installation(tmp_path, monkeypatch)
    label(env)
    raw = env.github.issues[7]
    payload = {"action": "labeled", "sender": raw["user"], "repository": {"full_name": PRODUCT}, "issue": raw, "label": raw["labels"][0]}
    app = create_app(env.engine, PRODUCT, github_secret="test-secret")
    response = post_webhook(app, payload, "delivery-before-restart", "test-secret")
    assert response.status_code == 200, response.text
    assert not env.workflow.plans.active(PRODUCT)
    env.engine = AutomationEngine(env.github, env.config)
    result = run(env)
    assert not result.success and "adoption" in result.target_reason
    assert len(env.planning.pulls) == 1
    assert post_webhook(app, payload, "delivery-before-restart", "test-secret").status_code == 200
    run(env)
    assert len(env.planning.pulls) == 1


@pytest.mark.asyncio
async def test_daemon_polls_owner_change_after_startup_and_retries_incomplete_discovery(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastcore.xtras import dict2obj

    env = installation(tmp_path, monkeypatch)
    label(env)
    raw = env.github.issues[7]
    calls = []
    fail_once = True

    def list_for_repo(owner, repo, **parameters):
        nonlocal fail_once
        assert owner + "/" + repo == PRODUCT
        calls.append(parameters)
        if fail_once:
            fail_once = False
            raise OSError("temporary native read failure")
        return dict2obj([raw, {**raw, "pull_request": {"url": "https://api.github.com/pulls/7"}}])

    original_api = env.github.api_for

    def api(repo, **kwargs):
        if kwargs.get("required_permissions") == {"issues": "read"}:
            return SimpleNamespace(issues=SimpleNamespace(list_for_repo=list_for_repo))
        return original_api(repo, **kwargs)

    monkeypatch.setattr(env.github, "api_for", api)
    with pytest.raises(OSError, match="native read failure"):
        await env.engine._discover_changed_submissions(PRODUCT)
    await env.engine._discover_changed_submissions(PRODUCT)
    assert calls[0]["since"] == calls[1]["since"]
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    assert not env.workflow.plans.active(PRODUCT)
    assert "adoption" in run(env).target_reason
    assert len(env.planning.pulls) == 1


@pytest.mark.parametrize("history", ["notes", "reopened", "incomplete"])
def test_native_preplan_replay_checks_only_changed_child_timeline(tmp_path, monkeypatch, history):
    env = installation(tmp_path, monkeypatch, (17, 19))
    label(env)
    original = deepcopy(env.github.issues[17])
    calls = []

    def timeline(repository, number):
        assert repository == PRODUCT
        calls.append(number)
        if number == 7:
            return deepcopy(env.events)
        assert number == 17
        if history == "incomplete":
            return None
        if history == "reopened":
            return [
                {"id": 2, "event": "closed", "created_at": "2026-11-03T09:01:00Z", "actor": {"id": 99, "type": "User"}},
                {"id": 3, "event": "reopened", "created_at": "2026-11-03T09:02:00Z", "actor": {"id": 99, "type": "User"}},
            ]
        return []

    monkeypatch.setattr(env.github, "get_issue_timeline_strict", timeline)
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", None)
    assert env.engine.observe_managed_issue(PRODUCT, 7).status == "deferred"
    assert calls == [7] and not env.prompts
    child = env.github.issues[17]
    child.update(title="Edited title", body=child["body"] + "\n## Notes\nLater context", updated_at="2026-11-03T09:02:00Z")
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", SPEC)
    env.engine = AutomationEngine(env.github, env.config)
    result = env.engine.observe_managed_issue(PRODUCT, 7)
    if history == "notes":
        assert result.status == "tracking", result
        source = env.prompts[0]["original_submitted_issues"][0]
        assert (source["title"], source["body"]) == (original["title"], original["body"])
    else:
        assert result.status == "deferred", result
        assert not env.workflow.plans.active(PRODUCT) and not env.prompts
    assert calls.count(17) == 1 and 19 not in calls


def _review_family(tmp_path, monkeypatch):
    env = installation(tmp_path, monkeypatch, (17, 19, 23))
    label(env)
    github = env.github
    env.writes = []
    env.fresh_after_write = set()
    read = github.get_blocked_by_strict

    def observe(repo, number, *, fresh=False):
        rows = read(repo, number, fresh=fresh)
        if fresh:
            env.fresh_after_write.add(number)
        return rows

    def mutate(repo_name, issue_number, dependency_id, *, add):
        env.writes.append((repo_name, issue_number, dependency_id, add))
        env.fresh_after_write.clear()
        target = next(number for number, issue in github.issues.items() if issue["id"] == dependency_id)
        current = set(github.dependencies[issue_number])
        if add:
            current.add(target)
        else:
            current.remove(target)
        github.dependencies[issue_number] = tuple(sorted(current))
        github.issues[issue_number]["updated_at"] = "2026-11-03T09:01:00Z"

    monkeypatch.setattr(github, "get_blocked_by_strict", observe)
    monkeypatch.setattr(github, "mutate_blocked_by_strict", mutate, raising=False)
    return env


def test_review_reverses_sibling_edge_before_drafting_and_keeps_undeclared_dependencies(tmp_path, monkeypatch):
    env = _review_family(tmp_path, monkeypatch)
    github = env.github
    github.dependencies.update({19: (17,), 23: (17,)})
    github.issues[17]["body"] = "Blocked-By: #19\n" + github.issues[17]["body"]
    github.issues[19]["body"] = "Blocked-By:\n" + github.issues[19]["body"]
    original = deepcopy(github.issues)
    answer = env.answer
    at_draft = []

    def draft(prompt):
        at_draft.append((dict(github.dependencies), set(env.fresh_after_write)))
        return answer(prompt)

    env.answer = draft
    result = run(env)
    plan = env.workflow.plans.by_root(PRODUCT, 7)
    assert plan and plan.groups == ((17, 19, 23),), result
    assert env.writes == [(PRODUCT, 19, original[17]["id"], False), (PRODUCT, 17, original[19]["id"], True)]
    assert len(at_draft) == 1
    dependencies, fresh = at_draft[0]
    assert dependencies == {7: (), 17: (19,), 19: (), 23: (17,)}
    assert {17, 19, 23} <= fresh
    for member in plan.children:
        assert member.dependencies == dependencies[member.issue]
        assert member.submission.body == original[member.issue]["body"]
        assert member.submission.source_identity.endswith(OLD)
    assert len(env.planning.pulls) == 1

    # A later drift on an accepted plan must not reactivate the writer.
    github.dependencies[17] = ()
    env.engine = AutomationEngine(github, env.config)
    assert env.engine.observe_managed_issue(PRODUCT, 7).status == "deferred"
    assert len(env.writes) == 2 and github.dependencies[17] == ()
    assert len(at_draft) == len(env.planning.pulls) == 1


@pytest.mark.parametrize("invalid", ["cycle", "mixed-cycle", "outside", "unauthorized", "unavailable"])
def test_review_validates_entire_family_and_submission_before_any_dependency_write(tmp_path, monkeypatch, invalid):
    env = _review_family(tmp_path, monkeypatch)
    github = env.github
    github.issues[17]["body"] = "Blocked-By: #19\n" + github.issues[17]["body"]
    if invalid == "cycle":
        github.issues[19]["body"] = "Blocked-By: #23\n" + github.issues[19]["body"]
        github.issues[23]["body"] = "Blocked-By: #19\n" + github.issues[23]["body"]
    elif invalid == "mixed-cycle":
        github.dependencies[19] = (17,)
    elif invalid == "unavailable":
        github.offline.add(23)
    elif invalid == "outside":
        github.issues[23]["body"] = "Blocked-By: #7\n" + github.issues[23]["body"]
    else:
        env.events[0]["actor"]["id"] = 99
    gate = env.engine.observe_managed_issue(PRODUCT, 7)
    assert gate.status == ("deferred" if invalid in {"unauthorized", "unavailable"} else "blocked"), gate
    assert not env.writes and not env.workflow.plans.active(PRODUCT)
    assert not env.prompts and not env.planning.pulls


@pytest.mark.parametrize("failure", ["delayed", "lost-response"])
def test_review_retries_partial_or_unconfirmed_dependencies_from_original_owner_event(tmp_path, monkeypatch, failure):
    env = _review_family(tmp_path, monkeypatch)
    github = env.github
    github.issues[23]["body"] = "Blocked-By: #17, #19\n" + github.issues[23]["body"]
    mutate = github.mutate_blocked_by_strict

    def interrupted(repo_name, issue_number, dependency_id, *, add):
        mutate(repo_name, issue_number, dependency_id, add=add)
        if failure == "lost-response":
            raise TimeoutError("Connection lost after applying the first edge")

    read = github.get_blocked_by_strict

    def delayed(repo, number, *, fresh=False):
        # A successful return is not evidence that GitHub exposes the edge yet.
        return [] if number == 23 else read(repo, number, fresh=fresh)

    monkeypatch.setattr(github, "mutate_blocked_by_strict", interrupted)
    if failure == "delayed":
        monkeypatch.setattr(github, "get_blocked_by_strict", delayed)
    result = run(env)
    assert result.target_outcome.value == "deferred" and result.refill_retry_required and result.retry_not_before, result
    assert env.writes and not env.workflow.plans.active(PRODUCT)
    assert not env.prompts and not env.planning.pulls
    if failure == "lost-response":
        assert len(github.dependencies[23]) == 1

    monkeypatch.setattr(github, "get_blocked_by_strict", read)
    monkeypatch.setattr(github, "mutate_blocked_by_strict", mutate)
    env.engine = AutomationEngine(github, env.config)
    gate = env.engine.observe_managed_issue(PRODUCT, 7)
    assert gate.status == "tracking", gate
    assert env.engine.observe_managed_issue(PRODUCT, 7).plan_id == gate.plan_id
    assert sorted(env.writes) == [(PRODUCT, 23, github.issues[n]["id"], True) for n in (17, 19)]
    assert github.dependencies[23] == (17, 19)
    assert len(env.planning.pulls) == 1
    assert [prompt["operation"] for prompt in env.prompts] == ["draft"]
    assert env.workflow.plans.by_root(PRODUCT, 7).member(23).submission.source_identity.endswith(OLD)


def test_review_rechecks_pinned_dependency_declaration_before_writing(tmp_path, monkeypatch):
    env = _review_family(tmp_path, monkeypatch)
    child = env.github.issues[23]
    child["body"] = "Blocked-By: #17\n" + child["body"]
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", None)
    first = env.engine.observe_managed_issue(PRODUCT, 7)
    assert first.status == "deferred" and "specification" in first.reason.lower() and not env.writes
    child.update(body=child["body"].replace("#17", "#19"), updated_at="2026-11-03T09:01:00Z")
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", SPEC)
    env.engine = AutomationEngine(env.github, env.config)
    second = env.engine.observe_managed_issue(PRODUCT, 7)
    assert second.status == "deferred", second
    assert not env.writes and not env.workflow.plans.active(PRODUCT)
    assert not env.prompts and not env.planning.pulls


@pytest.mark.parametrize("mode", ["stale-once", "unconfirmed", "unreadable"])
def test_review_waits_for_consistent_final_github_evidence(tmp_path, monkeypatch, mode):
    env = _review_family(tmp_path, monkeypatch)
    github = env.github
    github.issues[19]["body"] = "Blocked-By: #17\n" + github.issues[19]["body"]
    read = github.get_blocked_by_strict
    after = []

    def readback(repo, number, *, fresh=False):
        rows = read(repo, number, fresh=fresh)
        if env.writes and number == 19:
            after.append(fresh)
            if mode == "unreadable":
                raise TimeoutError("readback interrupted")
            if mode == "unconfirmed" or len(after) == 1:
                return []
        return rows

    monkeypatch.setattr(github, "get_blocked_by_strict", readback)
    result = run(env)
    assert after and all(after)
    assert result.target_outcome.value == "deferred" and result.refill_retry_required, result
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts and not env.planning.pulls
    monkeypatch.setattr(github, "get_blocked_by_strict", read)
    assert env.engine.observe_managed_issue(PRODUCT, 7).status == "tracking"
    assert env.writes == [(PRODUCT, 19, github.issues[17]["id"], True)]
    assert len(env.prompts) == len(env.planning.pulls) == 1


@pytest.mark.parametrize("change", ["revoked", "declaration", "moved"])
def test_review_revalidates_remaining_writes_after_partial_sync(tmp_path, monkeypatch, change):
    env = _review_family(tmp_path, monkeypatch)
    github = env.github
    child = github.issues[23]
    child["body"] = "Blocked-By: #17, #19\n" + child["body"]
    mutate = github.mutate_blocked_by_strict

    def intervene(repo, number, dependency_id, *, add):
        mutate(repo, number, dependency_id, add=add)
        if change == "revoked":
            github.issues[7]["labels"] = []
        elif change == "declaration":
            child["body"] = child["body"].replace("#17, #19", "#17")
        else:
            github.parents[19] = None

    monkeypatch.setattr(github, "mutate_blocked_by_strict", intervene)
    result = env.engine.observe_managed_issue(PRODUCT, 7)
    assert result.status == "deferred", result
    assert env.writes == [(PRODUCT, 23, github.issues[17]["id"], True)]
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts and not env.planning.pulls


def test_review_splits_oversized_originals_before_registration_without_losing_sibling_context(tmp_path, monkeypatch):
    env = _review_family(tmp_path, monkeypatch)
    github = env.github
    github.issues[23]["body"] = "Blocked-By: #17, #19\n" + github.issues[23]["body"]
    originals = {}
    for number in (17, 19, 23):
        github.issues[number]["body"] += f"\n## Context\n{'é' * 17000}\nEnd of {number}."
        originals[number] = github.issues[number]["body"]
    assert sum(map(len, originals.values())) < 96 * 1024 < sum(len(body.encode()) for body in originals.values())
    gate = env.engine.observe_managed_issue(PRODUCT, 7)
    assert gate.status == "tracking", gate
    plan = env.workflow.plans.by_root(PRODUCT, 7)
    assert plan.groups == ((17,), (19,), (23,)) and plan.member(23).dependencies == (17, 19)
    assert len(env.prompts) == len(env.planning.pulls) == 3
    for number, prompt in zip(originals, env.prompts, strict=True):
        (source,) = prompt["original_submitted_issues"]
        assert source["issue_number"] == number and source["body"] == originals[number]
        assert prompt["family"]["selected"] == [number]
        assert [child["issue"] for child in prompt["family"]["children"]] == list(originals)
    assert len(env.prompts[-1]["family"]["sibling_contracts"]) == 2
    env.engine = AutomationEngine(github, env.config)
    assert env.engine.observe_managed_issue(PRODUCT, 7).plan_id == plan.plan_id
    assert len(env.prompts) == len(env.planning.pulls) == 3 and len(env.writes) == 2


@pytest.mark.parametrize("case", ["missing", "linked", "partial", "conflict", "cycle", "ambiguous", "revision", "owner", "unconfirmed"])
def test_declared_tracking_children_precede_dependency_sync(tmp_path, monkeypatch, case):
    env = _review_family(tmp_path, monkeypatch)
    github = env.github
    children = (17, 19, 23)
    root = github.issues[7]
    root["body"] += "\n## Children\n" + "".join(f"- [ ] #{n} Work {n}\n" for n in children) + "\n## Notes\nRelated to #999."
    github.issues[19]["body"] = "Blocked-By: #17\n" + github.issues[19]["body"]
    if case != "linked":
        github.children[7] = ()
        github.parents.update(dict.fromkeys(children))
    if case == "conflict":
        github.parents[23] = 17
    if case == "cycle":
        github.issues[17]["body"] = "Blocked-By: #19\n" + github.issues[17]["body"]
    if case == "ambiguous":
        root["body"] = root["body"].replace("#23 Work", "#17 Work")

    linked = []

    def add(repo, parent, child, native_id):
        assert repo == PRODUCT and parent == 7 and native_id == github.issues[child]["id"]
        assert not env.prompts and not env.writes and github.parents[child] is None
        linked.append(child)
        github.children[7] += (child,)
        if case != "unconfirmed":
            github.parents[child] = parent
        env.events.append({"event": "sub_issue_added", "id": child, "created_at": "2026-11-03T09:01:00Z", "sub_issue": {"number": child, "repository": {"full_name": PRODUCT}}})
        root["updated_at"] = "2026-11-03T09:01:00Z"
        if child == 17:
            if case == "partial":
                raise OSError("lost GitHub response")
            if case == "revision":
                github.issues[19]["body"] += "\nChanged text"
            if case == "owner":
                label(env, who=99, at="2026-11-03T09:03:00Z", number=44)

    monkeypatch.setattr(github, "add_sub_issue_strict", add, raising=False)
    result = env.engine.observe_managed_issue(PRODUCT, 7)
    if case == "partial":
        assert result.status == "deferred" and linked == [17] and not env.writes and not env.prompts
        env.engine = AutomationEngine(github, env.config)
        result = env.engine.observe_managed_issue(PRODUCT, 7)
    if case in {"missing", "linked", "partial"}:
        assert result.status == "tracking", result
        assert linked == ([] if case == "linked" else list(children))
        assert env.writes == [(PRODUCT, 19, 10017, True)]
        assert env.workflow.plans.by_root(PRODUCT, 7).member_numbers == children
        assert len(env.prompts) == 1 and 999 not in github.reads
    else:
        assert not env.writes and not env.prompts and not env.workflow.plans.active(PRODUCT)
        if case in {"conflict", "cycle", "ambiguous"}:
            assert not linked
        if case in {"owner", "revision"}:
            assert linked == [17]
