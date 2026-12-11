"""An unrelated native reservation in a multi-slot repo is not missing history."""

import copy
import json
from contextlib import contextmanager
from dataclasses import replace
from json import loads
from unittest.mock import MagicMock

import httpx
import pytest

from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.cloud_run import CloudRun, CloudRunRepository
from auto_coder.codex_cloud_client import CodexCloudClient, _codex_followup_state_path
from auto_coder.codex_pr_attribution import CodexPrAttributionRepository, resolve_codex_pr_origin
from auto_coder.codex_wham_client import CodexWhamClient
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.pr_repair import ExistingPrRepairTarget, build_existing_pr_repair_prompt
from auto_coder.util.gh_cache import GitHubClient
from tests.issue_execution_support import admitted_cloud_publication
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_ordinary_repair_provenance import canonical  # noqa: F401
from tests.test_ordinary_source_birth import births, publisher_birth  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO

FOREIGN_TASK = "task_e_foreign"
FOREIGN_PR = PR + 1
FOREIGN_OWNER = ImplementationOwner("issue", 10)


@pytest.fixture
def two_owner_birth(ordinary, monkeypatch, request):
    _run, _old, _new, wham, github, _incarnation = ordinary
    control = getattr(request, "param", "valid")
    slots = ImplementationSlotRepository(REPO, 2)
    assert slots.reserve(FOREIGN_OWNER)
    incarnation = slots.establish_incarnation(FOREIGN_OWNER)
    CodexWorkAccounting(slots).initialize_fresh(FOREIGN_OWNER, incarnation)
    assert slots.record_implementation_pr(FOREIGN_OWNER, FOREIGN_PR)
    current = github.get_pull_request_metadata_strict.return_value
    current["base"]["repo"]["full_name"] = REPO
    assert resolve_codex_pr_origin(REPO, current, CloudRunRepository(REPO), CodexPrAttributionRepository(REPO)).origin is not None
    foreign_data = copy.deepcopy(github.get_pull_request_metadata_strict.return_value)
    foreign_data.update(number=FOREIGN_PR, body="Fixes #10")
    foreign_data["head"].update(ref="foreign-branch", sha="c" * 40)
    foreign = MagicMock()
    foreign_run = CloudRun(REPO, 10, 1, "codex-cloud", task_id=FOREIGN_TASK, backend_name="codex-cloud", launch_identity="launch-10", publication_head_repository=REPO, publication_head_ref="foreign-branch", pull_request_numbers=[FOREIGN_PR])
    admitted_cloud_publication(monkeypatch, foreign, foreign_data, foreign_run)
    foreign.get_pull_request_metadata_strict.return_value = foreign_data
    foreign_data["base"]["repo"]["full_name"] = REPO
    assert resolve_codex_pr_origin(REPO, foreign_data, CloudRunRepository(REPO), CodexPrAttributionRepository(REPO)).origin is not None
    target = ExistingPrRepairTarget(REPO, FOREIGN_PR, "foreign-branch", "main", "c" * 40)
    native_wham = CodexWhamClient(base_url="https://codex.invalid/backend-api/wham")
    monkeypatch.setattr(native_wham, "_get_headers", lambda: {"Authorization": "offline"})
    posts = []

    def captured(url, *, headers, json, timeout):
        assert url == "https://codex.invalid/backend-api/wham/tasks"
        assert json["follow_up"]["task_id"] == FOREIGN_TASK
        rows = list(loads(_codex_followup_state_path(REPO).read_text()).values())
        assert len(rows) == 2
        assert {row["repair_issue_number"] for row in rows} == {10}
        assert {row["repair_owner_incarnation"] for row in rows} == {incarnation}
        operations = CodexWorkAccounting(slots).snapshot(FOREIGN_OWNER, incarnation).operations
        operation = next(operation for operation in operations if operation.kind == "follow-up")
        assert operation.send_provenance.outcome == "reserved"
        posts.append(json)
        return httpx.Response(502, request=httpx.Request("POST", url))

    monkeypatch.setattr("auto_coder.codex_wham_client.httpx.post", captured)
    wham.resolve_latest_assistant_turn.side_effect = lambda task: task + "~assttrn_1"
    wham.send_follow_up.side_effect = native_wham.send_follow_up
    prompt = build_existing_pr_repair_prompt(target, "The existing authorized correction for the other Issue.", github_client=foreign)
    assert CodexCloudClient(repo_name=REPO).send_existing_pr_followup(FOREIGN_TASK, prompt, target, ("foreign-one", "foreign-two"), github=foreign) is False
    assert len(posts) == 1
    wham.send_follow_up.side_effect = None
    monkeypatch.setattr(GitHubClient, "get_instance", staticmethod(lambda: github))
    path = _codex_followup_state_path(REPO)
    native = json.loads(path.read_text())
    records = slots._read()
    operations = records[FOREIGN_OWNER.key][CodexWorkAccounting._FIELD]["operations"]
    operation = next(value for value in operations.values() if value["kind"] == "follow-up")
    if control == "unbound":
        for row in native.values():
            row["repair_owner_incarnation"] = ""
    elif control == "legacy":
        operation.pop("send_provenance")
    elif control == "wildcard":
        for field in ("pr_number", "head_sha", "head_branch", "base_branch"):
            operation["send_provenance"][field] = None
    elif control == "rotated-owner":
        records[FOREIGN_OWNER.key]["incarnation"] = "rotated-foreign"
    elif control == "ambiguous-task":
        run = CloudRunRepository(REPO).get(10, 1)
        CloudRunRepository(REPO).save(replace(run, issue_number=11))
    elif control == "colliding-owner":
        records[ImplementationOwner("issue", 9).key][CodexWorkAccounting._FIELD]["operations"]["collision"] = copy.deepcopy(operation)
    elif control == "ambiguous-operation":
        operations["collision"] = copy.deepcopy(operation)
    elif control == "malformed":
        native["unknown-extra"] = None
    elif control == "incomplete-group":
        native.pop(next(iter(native)))
    elif control == "wrong-head":
        next(iter(native.values()))["repair_head_sha"] = "d" * 40
    elif control == "missing-accounting":
        records[FOREIGN_OWNER.key].pop(CodexWorkAccounting._FIELD)
    elif control == "wrong-fingerprint":
        for row in native.values():
            row["message_fingerprint"] = "f" * 64
    elif control == "contradictory-status":
        operation["send_provenance"]["outcome"] = "accepted"
    elif control in {"untrusted-foreign", "untrusted-current"}:
        attribution = CodexPrAttributionRepository(REPO)
        data = json.loads(attribution.path.read_text())
        data["bindings"].pop(str(FOREIGN_PR if control == "untrusted-foreign" else PR))
        attribution.path.write_text(json.dumps(data))
    elif control == "same-subject":
        run = CloudRunRepository(REPO).get(10, 1)
        run.publication_head_ref = "work-branch"
        CloudRunRepository(REPO).save(run)
        operation["send_provenance"]["head_branch"] = "work-branch"
        for row in native.values():
            row["repair_head_branch"] = "work-branch"
    with slots._state_lock():
        slots._write(records)
    path.write_text(json.dumps(native))
    before = path.read_bytes()
    foreign_before = copy.deepcopy(records[FOREIGN_OWNER.key])
    serialize = ImplementationSlotRepository.serialize

    @contextmanager
    def only_current_lock(self, owner, *args, **kwargs):
        assert owner != FOREIGN_OWNER, "Foreign owner serialization below the current owner/state lock"
        with serialize(self, owner, *args, **kwargs):
            yield

    monkeypatch.setattr(ImplementationSlotRepository, "serialize", only_current_lock)
    produced = request.getfixturevalue("publisher_birth")
    return produced, posts, before, foreign_before


def test_two_active_owners_with_real_unknown_native_group_do_not_veto_birth(two_owner_birth):
    (produced, observations), posts, before, foreign_before = two_owner_birth
    assert observations[0]["ordinary-publication"]["seal"] is None
    row = births()["ordinary-publication"]
    assert row["coverage"] == {} and row["seal"] is not None
    assert row["snapshot"]["head_sha"] == HEAD
    assert len(posts) == 1
    slots = ImplementationSlotRepository(REPO, 2)
    assert slots._read()[FOREIGN_OWNER.key] == foreign_before
    assert _codex_followup_state_path(REPO).read_bytes() == before
    _run, _old, _new, _wham, github, _incarnation = produced
    retained_births = births()
    ledger = CanonicalPRBlockerLedger()
    intent = ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    for _restart in range(2):
        assert github._ordinary_publisher._recover_publication_intent(REPO, PR, intent.intent_id, intent.blocker_ids, "offline", ledger).success
        assert births() == retained_births
        assert slots._read()[FOREIGN_OWNER.key] == foreign_before
        assert _codex_followup_state_path(REPO).read_bytes() == before


@pytest.mark.parametrize(
    "two_owner_birth",
    ["unbound", "legacy", "wildcard", "rotated-owner", "ambiguous-task", "colliding-owner", "ambiguous-operation", "malformed", "incomplete-group", "wrong-head", "missing-accounting", "wrong-fingerprint", "contradictory-status", "untrusted-foreign", "untrusted-current", "same-subject"],
    indirect=True,
)
def test_unproved_foreign_row_remains_held_and_untouched(two_owner_birth):
    (produced, observations), posts, before, foreign_before = two_owner_birth
    assert observations[0] == {}
    assert births() == {}
    _run, _old, _new, _wham, github, _incarnation = produced
    assert len(posts) == 1 and github._ordinary_posts == []
    assert ImplementationSlotRepository(REPO, 2)._read()[FOREIGN_OWNER.key] == foreign_before
    assert _codex_followup_state_path(REPO).read_bytes() == before
    # Reconciliation can confirm the publication, but cannot enroll a missing birth.
    ledger = CanonicalPRBlockerLedger()
    intent = ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    assert github._ordinary_publisher._recover_publication_intent(REPO, PR, intent.intent_id, intent.blocker_ids, "offline", ledger).success
    assert births() == {}
    assert _codex_followup_state_path(REPO).read_bytes() == before


def test_ordinary_birth_is_not_an_exact_prepared_independent_pair_proposal(publisher_birth):
    from auto_coder.review_repair_separation import pair_context

    (run, old, new, _wham, github, _incarnation), _observations = publisher_birth
    assert births()["ordinary-publication"]["seal"] is not None
    run((old,))
    assert len(github._ordinary_posts) == 1
    before = _codex_followup_state_path(REPO).read_bytes()
    # Complete #3146 capture and a real birth cannot mint an exact ordinary
    # proposal or an independent verdict at the existing Strong-only boundary.
    rows = loads(before)
    assert all(row["ordinary_provenance"]["request"]["scope_disposition"] == "complete" for row in rows.values())
    assert pair_context(REPO, PR, new.comments[0].database_id) is None
    for _restart in range(2):
        result = run((old, new))
        assert result.delivered is False
        assert len(github._ordinary_posts) == 1
        assert _codex_followup_state_path(REPO).read_bytes() == before
