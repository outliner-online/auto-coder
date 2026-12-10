"""Ordinary discovery, restart and resubmission across the specification cutover."""

from copy import deepcopy
from datetime import datetime, timezone

import pytest

from auto_coder.automation_config import Candidate
from auto_coder.automation_engine import AutomationEngine
from auto_coder.managed_issue_intake import ManagedIssueIntake
from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_specification_workflow import PRODUCT, FamilyScenario, git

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
    monkeypatch.setattr(env.github, "get_issue_timeline_strict", lambda *_: deepcopy(env.events), raising=False)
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


@pytest.mark.parametrize("field", ["title", "body"])
def test_missing_pair_pins_complete_source_before_retry(tmp_path, monkeypatch, field):
    env = installation(tmp_path, monkeypatch, (17,))
    label(env)
    object.__setattr__(env.config, "SPECIFICATION_REPOSITORY", None)
    first = env.engine.observe_managed_issue(PRODUCT, 7)
    assert first.status == "deferred" and "specification" in first.reason.lower()
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts
    env.github.issues[17][field] += "\n" + ("## Context\nLater constraint" if field == "body" else "Different title")
    env.engine = AutomationEngine(env.github, env.config)
    second = env.engine.observe_managed_issue(PRODUCT, 7)
    assert second.status == "deferred" and "complete original Issue text does not match" in second.reason
    assert not env.workflow.plans.active(PRODUCT) and not env.prompts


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
