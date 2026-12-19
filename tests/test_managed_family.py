"""Qualified family intake, revision and restart with native GitHub relation boundaries."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest

from auto_coder.managed_family import FamilyBlocked, FamilyDeferred, ManagedFamilyAuthority, ManagedFamilyStore
from auto_coder.objective_evidence import ObjectiveAnchorStore
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.specification_work_state import WorkStateStore
from tests.test_specification_work_state import PAIR, PRODUCT, SPEC, authorize, binding


class FamilyNative:
    """Native Issue snapshots and relation endpoints for one explicitly admitted pair."""

    def __init__(self, pair, root, children=(), dependencies=None):
        self.pair = pair
        self.issues = {}
        self.parents = {}
        self.children = {}
        self.dependencies = {}
        self.reads = []
        self.offline = set()
        numbers = (root, *children)
        for n in numbers:
            repo = pair.implementation.canonical_name
            api_url = "https://api.github.com/repos/" + repo
            deps = tuple((dependencies or {}).get(n, ()))
            metadata = [f"Parent-Issue: #{root}"] if n != root else []
            if deps:
                metadata.append("Blocked-By: " + ", ".join(f"#{d}" for d in deps))
            text = "\n".join([*metadata, "", "## Objective", f"Deliver outcome {n}.", ""])
            self.issues[n] = {
                "id": 10000 + n,
                "number": n,
                "url": f"{api_url}/issues/{n}",
                "repository_url": api_url,
                "state": "open",
                "body": text,
                "title": f"Work {n}",
                "user": {"id": 7001, "login": "owner"},
                "html_url": f"https://github.com/{repo}/issues/{n}",
                "updated_at": "2026-11-03T09:00:00Z",
            }
            self.parents[n] = root if n != root else None
            self.children[n] = tuple(children) if n == root else ()
            self.dependencies[n] = deps

    def api_for(self, repo, **kwargs):
        return SimpleNamespace(
            repos=SimpleNamespace(get=lambda *_: {"full_name": repo, "id": self.pair.implementation.repository_id if repo == self.pair.implementation.canonical_name else self.pair.specification.repository_id}),
            git=SimpleNamespace(get_ref=lambda owner, name, ref: {"ref": "refs/" + ref, "object": {"type": "commit", "sha": "a" * 40}}),
        )

    def invalidate_issue_reads_for_adjudication(self, repo):
        assert repo == self.pair.implementation.canonical_name

    def get_issue_dispatch_snapshot_strict(self, repo, n, *, fresh=False):
        assert repo == self.pair.implementation.canonical_name
        self.reads.append(n)
        if n in self.offline:
            raise OSError("Cannot observe Issue")
        return dict(self.issues[n])

    def _link(self, n):
        return {k: self.issues[n][k] for k in ("id", "number", "url", "repository_url")}

    def get_parent_issue_details_strict(self, repo, n, *, fresh=False):
        parent = self.parents[n]
        return self._link(parent) if parent is not None else None

    def get_direct_sub_issues_strict(self, repo, n, *, fresh=False):
        return [self._link(child) for child in self.children[n]]

    def get_blocked_by_strict(self, repo, n, *, fresh=False):
        return [self._link(prerequisite) for prerequisite in self.dependencies[n]]


class FamilyScenario:
    def __init__(self, path, children=(17, 19, 23), deps=None):
        self.path = path
        self.github = FamilyNative(PAIR, 7, children, deps if deps is not None else {23: (17, 19)})
        self.work = WorkStateStore(path / "work")
        self.pairs = SpecificationPairStore(path / "pairs")
        self.anchors = ObjectiveAnchorStore(PRODUCT, path / "anchors.json")

    def service(self):
        return ManagedFamilyAuthority(self.github, store=ManagedFamilyStore(WorkStateStore(self.work.path)), pairs=SpecificationPairStore(self.pairs.path), anchors_for=lambda _: self.anchors)

    def submit(self, request="request", **kwargs):
        return self.service().submit(PRODUCT, 7, request, pair=PAIR, capture_submission=True, **kwargs)

    def formal(self, plan, group, attempt=None):
        b = replace(binding("spec", group), publication_attempt=attempt or plan.group_attempt(group), family_issue=plan.root.issue if len(group) > 1 else None, member_family_issues=tuple((n, plan.root.issue) for n in group) if len(group) > 1 else ())
        return self.work.register(b, PAIR, {n: self.work.work(PRODUCT, n).generation for n in group})


@pytest.mark.parametrize("children,groups,expected", [((), None, ((7,),)), ((19, 17, 23), None, ((17, 19, 23),)), ((17, 19, 23), ((23,), (19, 17)), ((17, 19), (23,)))])
def test_native_submission_restart_and_distinct_implementation_roles(tmp_path, children, groups, expected):
    env = FamilyScenario(tmp_path, children)
    plan = env.submit(groups=groups)
    assert plan.groups == expected and plan.tracking == bool(children)
    assert plan.member_numbers == (tuple(sorted(children)) if children else (7,))
    service = env.service()
    assert service.store.active(PRODUCT.upper()) == (plan,)
    assert service.store.by_root(PRODUCT, 7) == plan
    for n in plan.member_numbers:
        assert service.store.for_issue(PRODUCT.upper(), n) == plan
        group = plan.group_for(n)
        assert service.store.by_attempt(PRODUCT, plan.group_attempt(group)) == (plan, group)
        assert env.work.known_issue_id(PRODUCT, n) == plan.member(n).native_id
        assert env.pairs.read(PRODUCT, n, "resume") == PAIR
        assert not env.work.work(PRODUCT, n).adopted
    if children:
        assert plan.member(23).dependencies == (17, 19)
        assert not env.work.work(PRODUCT, 7).generation and env.pairs.read(PRODUCT, 7, "poll") is None
        with pytest.raises(FamilyBlocked):
            plan.group_for(7)
    service.verify(plan)
    env.github.offline.add(7)
    assert env.submit(groups=groups) == plan
    with pytest.raises(FamilyDeferred):
        service.verify(plan)
    assert service.store.for_issue("another/app", plan.member_numbers[0]) is None


@pytest.mark.parametrize(
    "fault,error",
    [
        ("lost-member", FamilyDeferred),
        ("bad-native-id", FamilyBlocked),
        ("native-pr", FamilyBlocked),
        ("duplicate", FamilyBlocked),
        ("unqualified", FamilyDeferred),
        ("foreign-child", FamilyBlocked),
        ("same-number-foreign-dependency", FamilyBlocked),
        ("wrong-parent", FamilyBlocked),
        ("missing-parent", FamilyDeferred),
        ("cycle", FamilyBlocked),
        ("self", FamilyBlocked),
        ("out-of-family", FamilyBlocked),
        ("unreadable-edge", FamilyDeferred),
        ("unsynced-edge", FamilyDeferred),
        ("nested-parent", FamilyBlocked),
        ("bad-declaration", FamilyBlocked),
        ("missing-objective", FamilyBlocked),
        ("different-pair", FamilyBlocked),
        ("omitted-group-member", FamilyBlocked),
        ("overlap", FamilyBlocked),
        ("count-drift", FamilyDeferred),
        ("wrong-ref", FamilyBlocked),
    ],
)
def test_incomplete_ambiguous_and_positive_invalid_graphs_are_distinguished(tmp_path, fault, error):
    env = FamilyScenario(tmp_path)
    gh = env.github
    groups = None
    if fault == "lost-member":
        gh.offline.add(19)
    elif fault == "bad-native-id":
        gh.issues[23]["id"] = gh.issues[19]["id"]
    elif fault == "native-pr":
        gh.issues[17]["pull_request"] = {}
    elif fault in {"duplicate", "unqualified", "foreign-child"}:
        row = gh._link(17)
        if fault == "unqualified":
            del row["url"]
        elif fault == "foreign-child":
            row["url"] = "https://api.github.com/repos/foreign/app/issues/17"
        normal = gh.get_direct_sub_issues_strict
        gh.get_direct_sub_issues_strict = lambda repo, n, *, fresh=False: [*normal(repo, n, fresh=fresh), row] if n == 7 else normal(repo, n, fresh=fresh)
    elif fault == "same-number-foreign-dependency":
        gh.get_blocked_by_strict = lambda repo, n, *, fresh=False: [{**gh._link(17), "url": "https://api.github.com/repos/foreign/app/issues/17"}] if n == 23 else []
    elif fault in {"wrong-parent", "missing-parent"}:
        gh.parents[19] = 17 if fault == "wrong-parent" else None
    elif fault in {"cycle", "self"}:
        dep = 23 if fault == "cycle" else 17
        gh.dependencies[17] = (dep,)
        gh.issues[17]["body"] = f"Blocked-By: #{dep}\n" + gh.issues[17]["body"]
    elif fault == "out-of-family":
        gh.dependencies[19] = (7,)
    elif fault == "unreadable-edge":
        gh.issues[19]["body"] = "Blocked-By: #500\n" + gh.issues[19]["body"]
    elif fault == "unsynced-edge":
        gh.dependencies[23] = (17,)
    elif fault == "nested-parent":
        gh.children[19] = (23,)
    elif fault == "bad-declaration":
        gh.issues[23]["body"] += "\nBlocked-By: elsewhere/project#55"
    elif fault == "missing-objective":
        gh.issues[19]["body"] = "Parent-Issue: #7\nNo objective heading."
    elif fault == "different-pair":
        env.pairs.bind(19, "first", replace(PAIR, specification=replace(PAIR.specification, target_branch="changed")))
    elif fault == "omitted-group-member":
        groups = ((17, 19),)
    elif fault == "overlap":
        groups = ((17, 19), (19, 23))
    elif fault == "count-drift":
        gh.issues[7]["sub_issues_summary"] = {"total": 1}
    else:
        native = gh.api_for

        def retarget(repo, **kwargs):
            api = native(repo, **kwargs)
            if repo == SPEC:
                api.git.get_ref = lambda *_: {"ref": "refs/heads/alien", "object": {"type": "commit", "sha": "f" * 40}}
            return api

        gh.api_for = retarget
    with pytest.raises(error):
        env.submit(groups=groups)
    assert not env.service().store.active(PRODUCT)
    assert not env.work.work(PRODUCT, 19).generation
    assert not env.anchors.has_confirmed_submission(17)


def test_double_collection_rejects_membership_race_before_any_anchor_or_pair(tmp_path):
    env = FamilyScenario(tmp_path)
    strict = env.github.get_direct_sub_issues_strict
    calls = []

    def changes(repo, n, *, fresh=False):
        assert fresh is True
        result = strict(repo, n, fresh=fresh)
        if n == 7:
            calls.append(n)
            if len(calls) == 2:
                result.pop()
        return result

    env.github.get_direct_sub_issues_strict = changes
    with pytest.raises(FamilyDeferred, match="native family or a submitted revision changed"):
        env.submit()
    assert calls == [7, 7]
    assert not env.anchors.has_confirmed_submission(7)
    assert env.pairs.read(PRODUCT, 17, "poll") is None


def test_polling_requires_confirmed_objectives_and_cannot_capture_or_revise(tmp_path):
    env = FamilyScenario(tmp_path)
    with pytest.raises(FamilyDeferred):
        env.service().submit(PRODUCT, 7, "ordinary", pair=PAIR)
    assert not env.anchors.has_confirmed_submission(7)
    original = env.submit()
    env.github.issues[19]["body"] = env.github.issues[19]["body"].replace("Deliver outcome 19", "Deliver a different outcome")
    with pytest.raises(FamilyBlocked):
        env.service().verify(original)
    with pytest.raises(FamilyBlocked, match="previous plan ID"):
        env.submit("implicit-revision")
    assert env.service().store.active(PRODUCT) == (original,)


def test_manual_closure_and_noncontract_edits_do_not_change_frozen_graph(tmp_path):
    env = FamilyScenario(tmp_path)
    plan = env.submit()
    env.github.issues[17].update(state="closed", updated_at="2026-12-03T14:00:00Z")
    env.github.issues[19]["body"] += "\n## Historical notes\nREQ-001: Old mutable text."
    env.service().verify(plan)
    assert env.work.work(PRODUCT, 17).terminal is None
    assert plan.member(23).dependencies == (17, 19)


def test_foreign_plan_request_collision_rolls_back_pair_and_role_registration(tmp_path):
    env = FamilyScenario(tmp_path)
    plan = env.submit()
    with pytest.raises(FamilyBlocked):
        env.submit(groups=((17,), (19, 23)))
    with pytest.raises(FamilyBlocked):
        env.service().submit(PRODUCT, 17, "request", pair=PAIR, capture_submission=True)
    assert env.service().store.by_root(PRODUCT, 7) == plan
    assert env.service().store.by_root(PRODUCT, 17) is None


def test_concurrent_explicit_submissions_choose_one_partition_and_new_work_identity(tmp_path):
    env = FamilyScenario(tmp_path)
    barrier = Barrier(2)

    def submit(request):
        service = env.service()
        barrier.wait()
        try:
            return service.submit(PRODUCT, 7, request, pair=PAIR, groups=((17, 19), (23,)) if request == "split" else None, capture_submission=True)
        except FamilyBlocked:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ("shared", "split")))
    winners = [outcome for outcome in results if outcome]
    assert len(winners) == 1 and env.service().store.active(PRODUCT) == tuple(winners)
    assert all(env.work.work(PRODUCT, n).generation == 1 for n in (17, 19, 23))


def test_stale_publications_cannot_register_after_revision_and_tracking_parent_never_adopts(tmp_path):
    env = FamilyScenario(tmp_path, deps={})
    original = env.submit()
    for attempt, group in [(original.group_attempt(original.groups[0]), (7,)), ("unregistered", (17, 19)), ("not-the-family-request", original.groups[0])]:
        with pytest.raises(FamilyBlocked):
            env.formal(original, group, attempt)
    split = env.submit("split", groups=((17,), (19,), (23,)), expected_plan_id=original.plan_id)
    assert split != original and replace(split.root, submission=None) == replace(original.root, submission=None)
    assert split.root.submission.body == original.root.submission.body
    assert split.root.submission.source_identity != original.root.submission.source_identity
    with pytest.raises(FamilyBlocked):
        env.service().verify(original)
    with pytest.raises(FamilyBlocked):
        env.formal(original, original.groups[0])
    op = env.formal(split, (19,))
    assert env.work.work(PRODUCT, 19).hold == op.binding.binding_id
    with pytest.raises(FamilyBlocked, match="Resolve active"):
        env.submit("revision-with-hold", expected_plan_id=split.plan_id)
    assert env.work.work(PRODUCT, 7).generation == 0


def test_explicit_revision_removes_cancelled_member_without_changing_original_history(tmp_path):
    env = FamilyScenario(tmp_path, deps={})
    original = env.submit()
    terminal = env.work.cancel(PRODUCT, 19, "abandoned", "Owner abandoned this member")
    env.github.children[7] = (17, 23)
    env.github.parents[19] = None
    with pytest.raises(FamilyBlocked):
        env.service().verify(original)
    revised = env.submit("owner-removes", expected_plan_id=original.plan_id)
    env.service().verify(revised)
    assert revised.member_numbers == (17, 23)
    assert env.work.work(PRODUCT, 19).terminal == terminal
    assert env.service().store.by_attempt(PRODUCT, original.group_attempt(original.groups[0])) == (original, original.groups[0])
    with pytest.raises(FamilyBlocked, match="removed"):
        env.service().store.for_issue(PRODUCT, 19)
    with pytest.raises(FamilyBlocked):
        env.submit()


def test_retained_terminal_gets_no_new_group_hold_or_implementation(tmp_path):
    env = FamilyScenario(tmp_path, deps={})
    initial = env.submit()
    prior = env.work.cancel(PRODUCT, 17, "stopped", "Explicit disposition")
    with pytest.raises(FamilyBlocked, match="terminal"):
        env.submit("mix", groups=((17, 19, 23),), expected_plan_id=initial.plan_id)
    revised = env.submit("keep", expected_plan_id=initial.plan_id)
    assert revised.groups == ((17,), (19, 23))
    assert env.submit("keep", expected_plan_id=initial.plan_id) == revised
    assert env.work.work(PRODUCT, 17).terminal == prior
    assert env.work.work(PRODUCT, 17).hold is None


def test_group_claim_and_authorization_fence_wrong_plan_and_allow_formal_current_amendment(tmp_path):
    env = FamilyScenario(tmp_path, children=(17, 19), deps={})
    plan = env.submit()
    initial = env.formal(plan, plan.groups[0])
    ticket = authorize(env.work, initial.binding)
    adopted = env.work.adopt(initial.binding.binding_id, ticket, "b" * 40)
    assert {r.issue_number for r in adopted} == {17, 19}
    amended = replace(initial.binding, binding_id="amendment", publication_attempt="owner-change", pr_number=67)
    op = env.work.register(amended, PAIR, {n: env.work.work(PRODUCT, n).generation for n in plan.member_numbers})
    assert op.binding == amended
    assert env.service().store.by_attempt(PRODUCT, "owner-change") == (plan, plan.groups[0])
    with pytest.raises(FamilyBlocked, match="Resolve active"):
        env.submit("revision", expected_plan_id=plan.plan_id)


@pytest.mark.parametrize("children,closed", [((), 7), ((17, 19), 7), ((17, 19), 19)])
def test_fresh_native_closed_work_cannot_start_an_initial_managed_submission(tmp_path, children, closed):
    env = FamilyScenario(tmp_path, children=children, deps={})
    env.github.issues[closed].update(state="closed", state_reason="not_planned")
    with pytest.raises(FamilyBlocked, match="must be open"):
        env.submit()
    assert not env.anchors.has_confirmed_submission(7)
    assert not env.service().store.active(PRODUCT)
    assert not env.work.terminal_work(PRODUCT)


def test_correct_group_attempt_cannot_be_registered_as_another_native_tracking_parent(tmp_path):
    env = FamilyScenario(tmp_path)
    plan = env.submit()
    group = plan.groups[0]
    wrong = replace(binding("wrong-parent", group), family_issue=999, member_family_issues=tuple((n, 999) for n in group), publication_attempt=plan.group_attempt(group))
    with pytest.raises(FamilyBlocked, match="another tracking parent"):
        env.work.register(wrong, PAIR, {n: env.work.work(PRODUCT, n).generation for n in group})
    assert all(not env.work.work(PRODUCT, n).hold for n in group)


@pytest.mark.parametrize("case", ["native", "declared", "unavailable", "independent", "foreign-same-number", "empty-body"])
def test_new_issue_attached_after_submission_cannot_inherit_legacy_authorization(tmp_path, case):
    env = FamilyScenario(tmp_path)
    env.submit()
    gh = env.github
    orphan = FamilyNative(PAIR, 25)
    gh.issues[25] = orphan.issues[25]
    gh.parents[25] = None
    if case == "native":
        gh.parents[25] = 7
    elif case == "declared":
        gh.issues[25]["body"] = "Parent-Issue: #7\n" + gh.issues[25]["body"]
    elif case == "unavailable":
        gh.get_parent_issue_details_strict = lambda *_: (_ for _ in ()).throw(TimeoutError("Missing native read"))
    elif case == "foreign-same-number":
        gh.get_parent_issue_details_strict = lambda *_: {"number": 7, "id": 78901, "url": "https://api.github.com/repos/other/app/issues/7"}
    elif case == "empty-body":
        gh.issues[25]["body"] = None
    store = env.service().store
    if case in {"native", "declared", "unavailable"}:
        with pytest.raises(FamilyDeferred if case == "unavailable" else FamilyBlocked):
            store.for_dispatch(gh, PRODUCT, 25)
    else:
        assert store.for_dispatch(gh, PRODUCT, 25) is None


def test_unsubmitted_repo_and_standalone_only_do_not_change_legacy_admission(tmp_path):
    env = FamilyScenario(tmp_path, children=(), deps={})
    store = env.service().store
    assert store.for_dispatch(None, PRODUCT, 25) is None
    env.submit()
    assert store.for_dispatch(None, PRODUCT, 25) is None
    assert store.for_dispatch(None, "other/product", 25) is None


def test_native_child_added_after_submission_is_fenced_at_explicit_processing_and_provider_entry(tmp_path, monkeypatch):
    from auto_coder.automation_config import AutomationConfig, Candidate, ExplicitTargetOutcome
    from auto_coder.automation_engine import AutomationEngine
    from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTO_CODER_ISSUE_STAGE_ROUTING_DB", str(tmp_path / "routing.sqlite"))
    gh = FamilyNative(PAIR, 7, (17, 19))
    authority = ManagedFamilyAuthority(gh)
    accepted = authority.submit(PRODUCT, 7, "submitted", pair=PAIR, capture_submission=True)
    gh.issues[25] = FamilyNative(PAIR, 25).issues[25]
    gh.issues[25].update(body="## Objective\nNew Issue not in the accepted plan\n\n## Requirements\nREQ-001: Run stale work.\n", labels=[{"name": "implementation-ready"}])
    gh.parents[25] = 7
    gh.children[25] = ()
    gh.dependencies[25] = ()
    gh.children[7] = (*gh.children[7], 25)
    config = AutomationConfig(repo_name=PRODUCT)
    engine = AutomationEngine(gh, config)
    monkeypatch.setattr(engine, "_is_issue_author_allowed", lambda _: True)
    monkeypatch.setattr(engine, "_cached_issue_refusal", lambda *_: pytest.fail("A newly attached child entered the legacy body workflow"))
    monkeypatch.setattr(engine, "_process_single_candidate_reserved", lambda *_: pytest.fail("An unsubmitted child received an implementation handoff"))
    result = engine._process_single_candidate_unified(PRODUCT, Candidate("issue", gh.issues[25], 0), config, explicit_only=True, force=True, origin="explicit-single-target")
    assert result.target_outcome is ExplicitTargetOutcome.BLOCKED and "intended member set" in result.target_reason
    assert engine._authorize_stale_jules_dispatch(PRODUCT, 25, gh.issues[25]) is None
    with pytest.raises(ManagedContractUnavailable, match="intended member set"):
        ManagedImplementationContracts(gh).resolve_attempt(PRODUCT, 25, "old", incarnation="old")
    assert authority.store.by_root(PRODUCT, 7) == accepted
    assert not authority.store.work.work(PRODUCT, 25).generation


def test_closure_fence_is_bound_to_current_submission(tmp_path):
    env = FamilyScenario(tmp_path, ())
    first = env.submit()
    current = env.submit("revision", expected_plan_id=first.plan_id)
    store = env.service().store
    with pytest.raises(FamilyBlocked, match="superseded"):
        store.fence_closed_root(first, "2026-11-04T00:00:00Z")
    assert store.unfinished_publications(PRODUCT) == (current,)
    store.fence_closed_root(current, "2026-11-04T00:00:00Z")
    store.settle_closure(current)
    assert env.service().store.unfinished_publications(PRODUCT) == ()
    assert store.active(PRODUCT) == (current,)
    with pytest.raises(FamilyBlocked, match="fresh open"):
        env.submit("stale", expected_plan_id=current.plan_id)
