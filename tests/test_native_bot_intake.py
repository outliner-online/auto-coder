"""Ordinary collector/worker regression with native GitHub doubles and a real store."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli_commands_management import management_group
from auto_coder.execution_trace import EventKind, Outcome, TraceCollector, get_trace_collector
from auto_coder.managed_family import FamilyDeferred, ManagedFamilyStore
from auto_coder.managed_issue_intake import DENIAL_FRESHNESS, NON_HUMAN_DENIAL, ManagedIssueIntake
from auto_coder.managed_specification_workflow import ManagedSpecificationWorkflow
from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_family import FamilyNative
from tests.test_specification_work_state import PAIR, PRODUCT, SPEC

ACTIVATION = datetime(2026, 11, 2, tzinfo=timezone.utc)
NEW = "2026-11-03T09:00:00Z"
BOT = {"id": 41898282, "login": "github-actions[bot]", "type": "Bot"}
HUMAN = {"id": 7001, "login": "owner", "type": "User"}


class NativeCollection(FamilyNative):
    def __init__(self):
        super().__init__(PAIR, 7)
        self.issues[7].update(created_at=NEW, updated_at=NEW, user=deepcopy(BOT), labels=["review-ready"])
        self.collections = 0
        self.native_lists = []
        self.invalidations = 0
        self.timeline_reads = 0
        self.list_mode = "complete"
        self.read_calls = []

    def get_open_prs_json(self, repository):
        assert repository == PRODUCT
        self.read_calls.append(("collector-prs", None))
        return []

    def clear_sub_issue_cache(self):
        pass

    def get_open_issues_json(self, repository):
        assert repository == PRODUCT
        self.read_calls.append(("collector-issues", None))
        self.collections += 1
        # Deliberately use the lossy production collector shape. It cannot
        # supply the native identity/type evidence needed to reuse a denial.
        return [{**{k: v for k, v in raw.items() if k not in {"id", "user"}}, "author_id": (raw.get("user") or {}).get("id")} for raw in deepcopy(list(self.issues.values())) if raw["state"] == "open"]

    def invalidate_issue_reads_for_adjudication(self, repository):
        super().invalidate_issue_reads_for_adjudication(repository)
        self.invalidations += 1

    def get_issue_timeline_strict(self, repository, number):
        self.read_calls.append(("timeline", number))
        self.timeline_reads += 1
        raw = self.issues[number]
        return [{"event": "labeled", "id": 77, "actor": deepcopy(raw["user"]), "created_at": raw["updated_at"], "label": {"name": "review-ready"}}]

    def get_issue_dispatch_snapshot_strict(self, repository, number, **options):
        self.read_calls.append(("strict", number))
        return super().get_issue_dispatch_snapshot_strict(repository, number, **options)

    def get_parent_issue_details_strict(self, repository, number, **options):
        self.read_calls.append(("parent", number))
        return super().get_parent_issue_details_strict(repository, number, **options)

    def get_direct_sub_issues_strict(self, repository, number, **options):
        self.read_calls.append(("children", number))
        return super().get_direct_sub_issues_strict(repository, number, **options)

    def get_blocked_by_strict(self, repository, number, **options):
        self.read_calls.append(("dependencies", number))
        return super().get_blocked_by_strict(repository, number, **options)

    def get_repository(self, repository):
        self.read_calls.append(("repository", repository))
        identity = PAIR.implementation if repository == PRODUCT else PAIR.specification
        assert repository in (PRODUCT, SPEC)
        return {"id": identity.repository_id, "full_name": repository, "default_branch": identity.target_branch}

    def get_repository_branch(self, repository, branch):
        self.read_calls.append(("branch", repository))
        assert branch == self.get_repository(repository)["default_branch"]
        return {"commit": {"sha": "a" * 40}}

    def api_for(self, repository, **options):
        api = super().api_for(repository, **options)
        original_get, original_ref = api.repos.get, api.git.get_ref

        def get(*args):
            self.read_calls.append(("repository-api", repository))
            return original_get(*args)

        def ref(*args):
            self.read_calls.append(("ref-api", repository))
            return original_ref(*args)

        api.repos.get, api.git.get_ref = get, ref

        def list_for_repo(owner, repo, **parameters):
            assert owner + "/" + repo == PRODUCT
            assert options == {"required_permissions": {"issues": "read"}, "extra_headers": {"Cache-Control": "no-cache"}}
            self.native_lists.append(parameters)
            self.read_calls.append(("native-list-page", parameters["page"]))
            if self.list_mode == "unavailable":
                raise OSError("Native list unavailable")
            if self.list_mode == "partial" and parameters["page"] == 2:
                raise OSError("Native list interrupted after first page")
            since = datetime.fromisoformat(parameters["since"])
            rows = [deepcopy(raw) for raw in self.issues.values() if raw["state"] == "open" and datetime.fromisoformat(raw["updated_at"].replace("Z", "+00:00")) > since]
            if self.list_mode == "incomplete":
                rows[0].pop("updated_at")
            if self.list_mode == "stale":
                rows[0]["updated_at"] = "2026-11-02T09:00:00Z"
            if self.list_mode == "absent":
                rows = []
            start = (parameters["page"] - 1) * parameters["per_page"]
            return rows[start : start + parameters["per_page"]]

        api.issues = SimpleNamespace(list_for_repo=list_for_repo)
        return api


@pytest.fixture
def scenario(monkeypatch):
    clock = SimpleNamespace(now=datetime.now(timezone.utc))

    class IntakeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz)

    monkeypatch.setattr("auto_coder.managed_issue_intake.datetime", IntakeClock)
    monkeypatch.setattr(TraceCollector, "_instance", None)
    github = NativeCollection()
    config = AutomationConfig(repo_name=PRODUCT)
    # Existing unrestricted owner policy still cannot admit a native Bot.
    object.__setattr__(config, "ISSUE_ALLOWLIST", None)
    object.__setattr__(config, "SPECIFICATION_REPOSITORY", SPEC)
    object.__setattr__(config, "SPECIFICATION_TARGET_BRANCH", PAIR.specification.target_branch)
    object.__setattr__(config, "MAIN_BRANCH", PAIR.implementation.target_branch)
    ManagedIssueIntake().activate(PRODUCT, since=ACTIVATION)
    effects = {"planning": 0, "reservation": 0, "provider": 0}

    class PlanningBoundary:
        def register_formal_change(self, *args):
            effects["planning"] += 1
            raise FamilyDeferred("Deterministic planning boundary reached")

    monkeypatch.setattr("auto_coder.managed_specification_workflow.specification_candidates_for_pair", lambda *_: PlanningBoundary())

    def reservation(*args, **kwargs):
        effects["reservation"] += 1
        raise AssertionError("Unexpected implementation reservation")

    def provider(*args, **kwargs):
        effects["provider"] += 1
        raise AssertionError("Unexpected implementation dispatch")

    monkeypatch.setattr("auto_coder.implementation_slots.ImplementationSlotRepository.reserve_new", reservation)
    monkeypatch.setattr(AutomationEngine, "_process_single_candidate_reserved", provider)
    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", lambda repository: github)
    monkeypatch.setattr("auto_coder.automation_config.AutomationConfig", lambda **_: config)
    return SimpleNamespace(github=github, config=config, engine=AutomationEngine(github, config), effects=effects, clock=clock)


def cycle(env, number=7):
    candidates = env.engine._get_candidates(PRODUCT)
    candidate = next(item for item in candidates if item.type == "issue" and item.data["number"] == number)
    return env.engine._process_single_candidate_unified(PRODUCT, candidate, env.config)


def assert_no_effects(env):
    assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}
    assert ManagedFamilyStore().active(PRODUCT) == ()
    assert WorkStateStore().work(PRODUCT, 7).reservation is None
    with WorkStateStore()._transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM specification_intake_events").fetchone()[0] == 0


@patch("auto_coder.dashboard.ui")
def test_bot_regular_cycles_restart_and_unrelated_human(mock_ui, scenario):
    from tests.test_dashboard_observability import _assert_required_stage_visible, _mounted_detail

    env = scenario
    original = deepcopy(env.github.issues)
    for index in range(4):
        if index == 2:
            env.engine = AutomationEngine(env.github, env.config)
        result = cycle(env)
        assert result.target_outcome.value == "blocked"
        assert result.target_reason == NON_HUMAN_DENIAL
        assert env.github.reads == [7]
        assert_no_effects(env)
    assert env.github.collections == 4
    assert env.github.native_lists == []
    assert env.github.invalidations == 1
    assert env.github.timeline_reads == 0
    assert env.github.issues == original
    trace = get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=7)
    stages = [event for event in trace.events if event.kind == EventKind.STAGE_RESULT and event.stage_id == "issue.specification-intake"]
    assert len(stages) == 4
    assert all(event.outcome == Outcome.BLOCKED.value and event.facts["reason"] == NON_HUMAN_DENIAL for event in stages)
    _assert_required_stage_visible(_mounted_detail(mock_ui, "issue", 7, PRODUCT), "specification intake")

    raw = deepcopy(env.github.issues[7])
    raw.update(id=10008, number=8, user=HUMAN, url=f"https://api.github.com/repos/{PRODUCT}/issues/8")
    env.github.issues[8] = raw
    env.github.parents[8], env.github.children[8], env.github.dependencies[8] = None, (), ()
    cycle(env, 8)
    assert ManagedFamilyStore().for_issue(PRODUCT, 8).member_numbers == (8,)
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    assert env.github.reads.count(7) == 1


@pytest.mark.parametrize("author", [None, {}, {"id": 41898282, "type": "Bot"}, {"id": True, "type": "Bot", "login": "bot"}, {"id": 41898282, "type": "Bot", "login": " "}, {"id": 41898282, "type": "User", "login": "github-actions[bot]"}, {"id": 41898282, "type": "Organization", "login": "bot"}])
def test_unknown_author_retries_and_recovers(scenario, author):
    env = scenario
    env.github.issues[7]["user"] = author
    for _ in range(2):
        result = cycle(env)
        assert result.target_outcome.value == "deferred"
        assert result.target_reason == "An open, identified Issue from an allowed owner is required"
        assert_no_effects(env)
    stages = [event for event in get_trace_collector().get_snapshot(repository=PRODUCT, item_type="issue", item_number=7).events if event.stage_id == "issue.specification-intake"]
    assert len(stages) == 2
    assert all(event.outcome == Outcome.DEFERRED.value and event.facts["reason"] != NON_HUMAN_DENIAL for event in stages)
    assert env.github.reads == [7, 7]
    assert env.github.native_lists == []
    env.engine = AutomationEngine(env.github, env.config)
    env.github.issues[7]["user"] = HUMAN
    cycle(env)
    assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}


@pytest.mark.parametrize("change", ["revision", "identity", "author", "closed", "incomplete", "unavailable", "stale"])
def test_denial_requires_current_complete_matching_evidence(scenario, change):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    raw = env.github.issues[7]
    if change == "revision":
        raw["updated_at"] = "2026-11-04T09:00:00Z"
    elif change == "identity":
        raw["id"] += 100
    elif change == "author":
        raw["user"] = None
    elif change == "closed":
        raw.update(state="closed", updated_at="2026-11-04T09:00:00Z")
    else:
        env.github.list_mode = change
    # The existing scheduled producer revokes changed/incomplete evidence;
    # closure arrives through the existing native invalidation entry.
    if change == "closed":
        run_inline(env.engine.invalidate_entity(PRODUCT, "issue", 7, delivery_id="native-closure", event_type="issues", action="closed", issue_snapshot=deepcopy(raw)))
    else:
        try:
            ManagedIssueIntake().changed(env.github, PRODUCT, ACTIVATION, env.clock.now)
        except (OSError, FamilyDeferred):
            assert change in {"unavailable", "incomplete"}
    # Direct worker wake also uses production intake; closed Issues naturally
    # disappear from the routine open collection.
    second = env.engine.observe_managed_issue(PRODUCT, 7)
    assert env.github.reads == [7, 7]
    assert second.status == ("deferred" if change in {"author", "closed"} else "blocked")
    assert_no_effects(env)
    env.github.list_mode = "complete"
    raw.update(state="open", user=HUMAN, updated_at="2026-11-05T09:00:00Z")
    env.engine = AutomationEngine(env.github, env.config)
    cycle(env)
    assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}


def test_normal_changed_discovery_preserves_window_and_does_not_admit(scenario):
    env = scenario

    async def discover():
        env.github.list_mode = "unavailable"
        with pytest.raises(OSError, match="Native list unavailable"):
            await env.engine._discover_changed_submissions(PRODUCT)
        env.github.list_mode = "complete"
        await asyncio.wait_for(env.engine._discover_changed_submissions(PRODUCT), timeout=5)

    run_inline(discover())
    assert env.engine.invalidations.pending_count(PRODUCT) == 1
    assert [parameters["since"] for parameters in env.github.native_lists] == [ACTIVATION.isoformat()] * 2
    assert env.github.reads == []
    assert_no_effects(env)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7]
    assert_no_effects(env)


def run_inline(coroutine):
    """Run real scheduler methods with only thread offload made deterministic."""

    async def inline_offload(function, *args, **kwargs):
        return function(*args, **kwargs)

    with patch("asyncio.to_thread", inline_offload):
        return asyncio.run(coroutine)


def test_explicit_management_submission_supersedes_native_denial(scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    # The operator CLI constructs its separately configured controller client.
    result = CliRunner().invoke(management_group, ["submit-work", "--repo", PRODUCT, "--issue", "7", "--request-id", "explicit-operator-intent"])
    assert result.exit_code == 0, result.output
    plan = ManagedFamilyStore().for_issue(PRODUCT, 7)
    assert plan is not None
    reads = len(env.github.reads)
    env.engine = AutomationEngine(env.github, env.config)
    result = cycle(env)
    assert result.target_reason != NON_HUMAN_DENIAL
    assert "adoption" in result.target_reason
    assert ManagedFamilyStore().for_issue(PRODUCT, 7) == plan
    assert len(env.github.reads) > reads  # Accepted authority still gets normal verification.
    assert env.github.native_lists == []
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}


def test_unrelated_tracking_family_does_not_repeat_denied_issue_topology_reads(scenario):
    env = scenario
    other = FamilyNative(PAIR, 20, (21,))
    for field in ("issues", "parents", "children", "dependencies"):
        getattr(env.github, field).update(getattr(other, field))
    workflow = ManagedSpecificationWorkflow(env.github, env.config)
    accepted = workflow.authority.submit(PRODUCT, 20, "explicit-other-family", pair=PAIR, capture_submission=True)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    first_reads = env.github.reads.count(7)
    assert first_reads > 0
    for _ in range(2):
        env.engine = AutomationEngine(env.github, env.config)
        assert cycle(env).target_reason == NON_HUMAN_DENIAL
        assert env.github.reads.count(7) == first_reads
        assert env.effects == {"planning": 0, "reservation": 0, "provider": 0}
        assert ManagedFamilyStore().for_issue(PRODUCT, 20) == accepted


def test_identified_disallowed_human_remains_blocked(scenario):
    env = scenario
    env.github.issues[7]["user"] = HUMAN
    object.__setattr__(env.config, "ISSUE_ALLOWLIST", [999])
    assert env.engine._get_candidates(PRODUCT) == []
    result = env.engine.observe_managed_issue(PRODUCT, 7)
    assert result.status == "blocked" and result.reason == "An allowed owner must submit the Issue"
    assert_no_effects(env)


def test_unchanged_bot_does_not_add_paginated_collection_reads(scenario):
    env = scenario
    listing = [deepcopy(env.github.issues[7])]
    for number in range(8, 258):
        raw = deepcopy(listing[0])
        raw.update(id=10000 + number, number=number, url=f"https://api.github.com/repos/{PRODUCT}/issues/{number}", updated_at="2026-11-04T09:00:00Z")
        listing.append(raw)
    requests = []
    original_api = env.github.api_for

    def api_for(repository, **options):
        api = original_api(repository, **options)

        def pages(owner, repo, **parameters):
            requests.append(parameters["page"])
            start = (parameters["page"] - 1) * parameters["per_page"]
            return deepcopy(listing[start : start + parameters["per_page"]])

        api.issues = SimpleNamespace(list_for_repo=pages)
        return api

    env.github.api_for = api_for
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    initial_reads = len(env.github.reads) + len(requests)
    initial_ports = len(env.github.read_calls)
    for _ in range(3):
        assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert len(env.github.reads) + len(requests) == initial_reads
    assert requests == []
    assert env.github.read_calls[initial_ports:] == [("collector-prs", None), ("collector-issues", None)] * 3
    assert_no_effects(env)


def add_issue(env, number, *, bot=False):
    raw = deepcopy(env.github.issues[7])
    raw.update(id=10000 + number, number=number, url=f"https://api.github.com/repos/{PRODUCT}/issues/{number}", user=deepcopy(BOT if bot else HUMAN))
    if not bot:
        raw["created_at"] = raw["updated_at"] = "2026-11-04T09:00:00Z"
    env.github.issues[number] = raw
    env.github.parents[number], env.github.children[number], env.github.dependencies[number] = None, (), ()


def test_multiple_bots_share_scheduled_pages_without_candidate_read_fanout(scenario):
    env = scenario
    add_issue(env, 8, bot=True)
    for number in range(9, 259):
        add_issue(env, number)
    for number in (7, 8):
        assert cycle(env, number).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 8]
    assert env.github.native_lists == []
    # One already scheduled repository collection, shared by every candidate.
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert [parameters["page"] for parameters in env.github.native_lists] == [1, 2, 3]
    total_native_reads = len(env.github.reads) + len(env.github.native_lists)
    total_ports = len(env.github.read_calls)
    collections = env.github.collections
    for _ in range(3):
        env.engine = AutomationEngine(env.github, env.config)
        for number in (7, 8):
            assert cycle(env, number).target_reason == NON_HUMAN_DENIAL
            assert len(env.github.reads) + len(env.github.native_lists) == total_native_reads
    assert env.github.collections - collections == 6  # Only the six normal collector passes.
    assert env.github.read_calls[total_ports:] == [("collector-prs", None), ("collector-issues", None)] * 6
    assert_no_effects(env)
    cycle(env, 9)
    assert ManagedFamilyStore().for_issue(PRODUCT, 9) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}


def test_expiry_restart_and_absence_use_one_targeted_read_without_scan(scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    env.clock.now += DENIAL_FRESHNESS - timedelta(seconds=1)
    env.github.list_mode = "absent"
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    pages = len(env.github.native_lists)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7]
    # Absence has not renewed freshness or proved closure.
    env.clock.now += timedelta(seconds=1)
    env.engine = AutomationEngine(env.github, env.config)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert len(env.github.native_lists) == pages
    assert_no_effects(env)


def test_partial_scheduled_pages_do_not_renew_denials(scenario):
    env = scenario
    for number in range(8, 258):
        add_issue(env, number)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    env.clock.now += timedelta(minutes=1)
    env.github.list_mode = "partial"
    with pytest.raises(OSError, match="after first page"):
        run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert [parameters["page"] for parameters in env.github.native_lists] == [1, 2]
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert len(env.github.native_lists) == 2
    assert_no_effects(env)


@pytest.mark.parametrize("change", ["revision", "identity", "missing-author", "human"])
def test_complete_shared_changes_trigger_strict_evaluation_once(scenario, change):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    raw = env.github.issues[7]
    if change == "revision":
        raw["updated_at"] = "2026-11-04T09:00:00Z"
    elif change == "identity":
        raw["id"] += 100
    else:
        raw["user"] = None if change == "missing-author" else deepcopy(HUMAN)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    pages = len(env.github.native_lists)
    cycle(env)
    assert env.github.reads.count(7) >= 2
    if change in {"revision", "identity"}:
        assert env.github.reads == [7, 7]
        assert cycle(env).target_reason == NON_HUMAN_DENIAL
        assert env.github.reads == [7, 7]
        assert_no_effects(env)
    elif change == "human":
        assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
        assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    else:
        assert_no_effects(env)
        raw["user"] = deepcopy(HUMAN)
        cycle(env)
        assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
    assert len(env.github.native_lists) == pages


def test_arbitrary_delivery_identity_never_supplies_authority(scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    run_inline(env.engine.invalidate_entity(PRODUCT, "issue", 7, event_type="issues", delivery_id="invented:new-native-authority", action="edited"))
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert env.github.native_lists == []
    assert_no_effects(env)


def test_matching_complete_shared_evidence_renews_only_its_exact_scope(scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    env.clock.now += DENIAL_FRESHNESS - timedelta(seconds=1)
    run_inline(env.engine._discover_changed_submissions(PRODUCT))
    assert len(env.github.native_lists) == 1
    env.clock.now += DENIAL_FRESHNESS - timedelta(seconds=1)
    env.engine = AutomationEngine(env.github, env.config)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7]
    assert len(env.github.native_lists) == 1
    env.clock.now += timedelta(seconds=1)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert_no_effects(env)


def test_expired_denial_cannot_hide_unavailable_then_recovered_native_author(scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    env.clock.now += DENIAL_FRESHNESS
    env.github.offline.add(7)
    result = cycle(env)
    assert result.target_outcome.value == "deferred"
    assert result.target_reason != NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert_no_effects(env)
    env.github.offline.clear()
    env.github.issues[7]["user"] = deepcopy(HUMAN)
    cycle(env)
    assert ManagedFamilyStore().for_issue(PRODUCT, 7) is not None
    assert env.effects == {"planning": 1, "reservation": 0, "provider": 0}
    assert env.github.native_lists == []


def test_untimed_first_candidate_record_migrates_as_stale(scenario):
    env = scenario
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    with WorkStateStore()._transaction(write=True) as db:
        db.execute("ALTER TABLE specification_intake_denials DROP COLUMN verified_at")
    env.engine = AutomationEngine(env.github, env.config)
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert cycle(env).target_reason == NON_HUMAN_DENIAL
    assert env.github.reads == [7, 7]
    assert env.github.native_lists == []
    assert_no_effects(env)
