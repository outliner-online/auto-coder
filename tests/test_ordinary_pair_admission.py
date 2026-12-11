"""Ordinary pair admission through real native authority and captured transport."""

import copy
import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.codex_cloud_client import _codex_followup_state_path
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.ordinary_pair_admission import fresh_preparation, ordinary_pair_context
from auto_coder.ordinary_repair_proposal import PreparedOrdinaryProposal
from auto_coder.review_adjudication import Decision, RepairSeparation, render_decision
from auto_coder.review_adjudication_github import AdjudicationContextStore, ReviewAdjudicationService
from auto_coder.review_repair_separation import pair_context, public_pair_reference, require_ordinary_pair
from auto_coder.strong_correction_scope import digest
from auto_coder.util.gh_cache import ReviewThreadComment
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_ordinary_repair_proposal import prospective, register_covering, stored  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO, TASK


def decide(env, monkeypatch, *, relation="DISJOINT", actor=8, scope=None):
    monkeypatch.setattr(pr_processor, "get_pr_review_allowlist_from_config", lambda **_: [7])
    monkeypatch.setattr(pr_processor, "get_review_adjudicator_allowlist_from_config", lambda **_: [7, 8])
    service = ReviewAdjudicationService(env.github, AdjudicationContextStore(pr_processor._adjudication_context_store_path()))
    snapshots = service.refresh(REPO, PR, env.live, (9,), (7,), (7, 8))
    context = next(snapshot.context for snapshot in snapshots if snapshot.context.root_comment_id == 110)
    scope = digest(pair_context(REPO, PR, 110)) if scope is None else scope
    decision = Decision(str(uuid.uuid4()), context.context_id, HEAD, context.contract_digest, "UPHOLD", "FIX", (), "The complete corrective effects in these exact retained scopes are disjoint.", "chatgpt-assisted", repair_separation=RepairSeparation(scope, relation))
    comment = ReviewThreadComment(120, render_decision(decision), "native-adjudicator", actor, "User", "2026-01-04T00:00:00Z", "2026-01-04T00:00:00Z", 110)
    env.new.comments.append(comment)
    service.refresh(REPO, PR, env.live, (9,), (7,), (7, 8))
    return comment


def prepare(env):
    env.run((env.old, env.new))
    assert len(stored(env)) == 1, env.stage_errors
    return PreparedOrdinaryProposal(**next(iter(stored(env).values()))["proposal"])


def test_real_ordinary_pair_context_projection_and_fresh_exact_render(prospective, monkeypatch):
    env = prospective
    proposal = prepare(env)
    native = _codex_followup_state_path(REPO).read_bytes()
    before = env.slots.storage_path.read_bytes()
    context = ordinary_pair_context(REPO, PR, 110)
    assert pair_context(REPO, PR, 110) == context
    assert context["kind"] == "prepared-ordinary" and context["proposal_revision"] == proposal.revision
    public = public_pair_reference(REPO, PR, 110, [env.old, env.new], (7,))
    assert public.scope_sha256 == digest(context) and public.comment_ids == (100, 110)
    assert not any(secret in json.dumps(public.__dict__) for secret in (proposal.task_id, proposal.owner_incarnation, proposal.message, proposal.older[0].operation_id))
    with pytest.raises(ValueError, match="DISJOINT"):
        require_ordinary_pair(proposal, env.github)
    decide(env, monkeypatch)
    authority = require_ordinary_pair(proposal, env.github)
    assert authority.scope_sha256 == public.scope_sha256
    assert fresh_preparation(proposal, env.github).proposal == proposal
    assert _codex_followup_state_path(REPO).read_bytes() == native
    assert env.slots.storage_path.read_bytes() == before
    assert len(env.posts) == 1


@pytest.mark.parametrize("status", [200, 502])
def test_controller_sends_only_exact_independently_verified_ordinary_once(prospective, monkeypatch, status):
    env = prospective
    proposal = prepare(env)
    path = _codex_followup_state_path(REPO)
    original_bytes = path.read_bytes()
    native = json.loads(original_bytes)
    operations = env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]["operations"]
    decide(env, monkeypatch)
    decode = json.loads
    events = []
    record_stage = pr_processor._record_pr_stage

    def observed_stage(*args, **kwargs):
        if len(args) > 4 and args[4].get("effect") == "ordinary-pair-correction":
            events.append((args[3], args[4]))
        return record_stage(*args, **kwargs)

    monkeypatch.setattr(pr_processor, "_record_pr_stage", observed_stage)

    def captured(url, *, headers, json, timeout):
        assert url == "https://codex.invalid/backend-api/wham/tasks"
        accounting = env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]
        assert accounting["ordinary_prepared_attempts"][proposal.birth_id]["wire_sha256"] == proposal.wire_sha256
        rows = decode(path.read_bytes())
        assert {key: rows[key] for key in native} == native
        env.posts.append(json)
        return httpx.Response(status, request=httpx.Request("POST", url))

    monkeypatch.setattr("auto_coder.codex_wham_client.httpx.post", captured)
    result = env.run((env.old, env.new))
    assert len(env.posts) == 2, (result, env.stage_errors)
    assert result.delivered == (status == 200)
    assert len(events) == 1
    outcome, facts = events[0]
    assert outcome is (pr_processor.Outcome.ACCEPTED_HANDOFF if status == 200 else pr_processor.Outcome.DEFERRED)
    assert facts["reason"] == ("ordinary_pair_native_confirmed" if status == 200 else "ordinary_pair_native_unconfirmed")
    assert facts["handoff"] == ("DISPATCHED" if status == 200 else "PENDING")
    assert not any(private in json.dumps(facts) for private in (proposal.task_id, proposal.owner_incarnation, proposal.message, proposal.older[0].operation_id))
    sent = json.dumps(env.posts[-1])
    assert env.posts[-1]["input_items"][0]["content"][0]["text"] == proposal.prepared_task
    assert env.posts[-1]["follow_up"] == {"task_id": TASK, "turn_id": TASK + "~assttrn_1", "run_environment_in_qa_mode": False}
    assert "Correct only distinct boundary 2" in sent and "Correct only distinct boundary 1" not in sent
    old_request = json.loads(proposal.older[0].capture_json)["request"]
    assert tuple(old_request["members"][0]["requirements"]) == proposal.validate().members[0].requirements
    after = json.loads(path.read_bytes())
    assert {key: after[key] for key in native} == native
    assert original_bytes.strip()[1:-1].strip() in path.read_bytes()
    retained = env.ledger.get_repair_bundle(proposal.validate().bundle_id)
    assert json.loads(json.dumps(asdict(retained))) == json.loads(proposal.bundle_json)
    old_bundle = json.loads(proposal.older[0].authoritative_bundle_json)
    assert json.loads(json.dumps(asdict(env.ledger.get_repair_bundle(old_bundle["bundle_id"])))) == old_bundle
    accounting = env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]
    assert {key: accounting["operations"][key] for key in operations} == operations
    assert accounting["ordinary_prepared_attempts"][proposal.birth_id]["proposal_revision"] == proposal.revision
    before_restart = path.read_bytes()
    for _restart in range(2):
        env.run((env.old, env.new))
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda _: env.run((env.old, env.new)), range(2)))
    assert len(env.posts) == 2
    assert path.read_bytes() == before_restart


@pytest.mark.parametrize("relation,actor,scope", [("OVERLAP", 8, None), ("UNVERIFIED", 8, None), ("DISJOINT", 7, None), ("DISJOINT", 99, None), ("DISJOINT", 8, "0" * 64)])
def test_no_applicable_independent_exact_disjoint_never_sends(prospective, monkeypatch, relation, actor, scope):
    env = prospective
    prepare(env)
    decide(env, monkeypatch, relation=relation, actor=actor, scope=scope)
    native = _codex_followup_state_path(REPO).read_bytes()
    before = copy.deepcopy(env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD])
    for _poll in range(2):
        assert not env.run((env.old, env.new)).delivered
    assert len(env.posts) == 1
    assert _codex_followup_state_path(REPO).read_bytes() == native
    assert env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD] == before


@pytest.mark.parametrize(
    "change",
    [
        "head",
        "base",
        "incarnation",
        "launch",
        "generation",
        "adoption",
        "old-source",
        "new-source",
        "missing-source",
        "missing-review",
        "resolved",
        "proof-edit",
        "proof-deleted",
        "missing-birth",
        "missing-seal",
        "coverage",
        "proposal",
        "index",
        "attempt",
        "missing-capture",
        "legacy-scope",
        "wrong-wire",
        "unknown-native",
        "malformed-native",
        "extra-operation",
    ],
)
def test_revoked_mismatched_legacy_or_unbounded_comparison_never_sends(prospective, monkeypatch, change):
    from auto_coder.ordinary_pair_admission import ATTEMPTS_FIELD
    from auto_coder.ordinary_repair_proposal import FIELD, INDEX_FIELD
    from auto_coder.ordinary_source_birth import FIELD as BIRTHS_FIELD

    env = prospective
    proposal = prepare(env)
    comment = decide(env, monkeypatch)
    path = _codex_followup_state_path(REPO)
    native = json.loads(path.read_bytes())
    records = env.slots._read()
    accounting = records[env.owner.key][CodexWorkAccounting._FIELD]
    if change in {"head", "base"}:
        env.live[change]["sha"] = "c" * 40
    elif change == "incarnation":
        records[env.owner.key]["incarnation"] = "other-incarnation"
    elif change == "launch":
        from auto_coder.cloud_run import CloudRunRepository

        runs = CloudRunRepository(REPO)
        run = runs.list_all()[0]
        run.launch_identity = "other-launch"
        runs.save(run)
    elif change == "generation":
        from auto_coder.pr_review_cycle import PrReviewCycleRepository

        cycle = PrReviewCycleRepository(REPO)
        cycle.mark_closed(PR)
        cycle.mark_reopened(PR)
    elif change == "adoption":
        from auto_coder.specification_work_state import WorkStateStore

        with WorkStateStore()._transaction(write=True) as db:
            db.execute("UPDATE work SET adoption='missing-adoption' WHERE repo=? AND issue=9", (REPO,))
    elif change == "old-source":
        env.old.comments[0].body += "\nEdited old source"
    elif change == "new-source":
        env.new.comments[0].body += "\nEdited current source"
    elif change == "missing-source":
        env.github.get_pr_review_threads_strict.side_effect = lambda *_: [env.old]
    elif change == "missing-review":
        env.reviews.pop(502)
    elif change == "resolved":
        env.new.is_resolved = True
    elif change == "proof-edit":
        comment.body += "\nEdited native decision"
        comment.updated_at = "2026-01-05T00:00:00Z"
    elif change == "proof-deleted":
        env.new.comments.remove(comment)
    elif change == "missing-birth":
        accounting[BIRTHS_FIELD].pop(proposal.birth_id)
    elif change == "missing-seal":
        accounting[BIRTHS_FIELD][proposal.birth_id]["seal"] = None
    elif change == "coverage":
        accounting[BIRTHS_FIELD][proposal.birth_id]["coverage"] = {}
    elif change == "proposal":
        accounting[FIELD][proposal.birth_id]["proposal"]["message"] += "changed"
    elif change == "index":
        accounting[INDEX_FIELD][proposal.birth_id] = "0" * 64
    elif change == "attempt":
        accounting[ATTEMPTS_FIELD] = {proposal.birth_id: None}
    elif change == "missing-capture":
        next(iter(native.values())).pop("ordinary_provenance")
    elif change == "legacy-scope":
        next(iter(native.values()))["ordinary_provenance"]["request"]["scope_disposition"] = "incomplete"
    elif change == "wrong-wire":
        next(iter(native.values()))["ordinary_provenance"]["wire_sha256"] = "0" * 64
    elif change == "unknown-native":
        extra = copy.deepcopy(next(iter(native.values())))
        extra["logical_identity"] = "unknown-logical-membership"
        native[hashlib.sha256(f"{TASK}\0unknown-logical-membership".encode()).hexdigest()] = extra
    elif change == "malformed-native":
        native["opaque-extra"] = None
    with env.slots._state_lock():
        env.slots._write(records)
    path.write_text(json.dumps(native))
    if change == "extra-operation":
        register_covering(env, "later-wildcard")
    before = path.read_bytes()
    operations = copy.deepcopy(env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]["operations"])
    for _restart in range(2):
        assert not env.run((env.old, env.new)).delivered
    assert len(env.posts) == 1
    assert path.read_bytes() == before
    assert env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]["operations"] == operations


def test_two_fresh_controller_workers_reserve_one_exact_request(prospective, monkeypatch):
    env = prospective
    proposal = prepare(env)
    decide(env, monkeypatch)
    old = json.loads(_codex_followup_state_path(REPO).read_bytes())
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda _: env.run((env.old, env.new)), range(2)))
    assert len(env.posts) == 2
    assert env.posts[-1]["input_items"][0]["content"][0]["text"] == proposal.prepared_task
    after = json.loads(_codex_followup_state_path(REPO).read_bytes())
    assert {key: after[key] for key in old} == old


@pytest.mark.parametrize("change", ["proof", "owner", "generation", "native", "physical-source"])
def test_last_reservation_race_fails_closed_without_wire_or_old_upgrade(prospective, monkeypatch, change):
    from auto_coder.review_adjudication import AdjudicationLedger

    env = prospective
    proposal = prepare(env)
    decide(env, monkeypatch)
    original = CodexWorkAccounting.register
    path = _codex_followup_state_path(REPO)
    initial = path.read_bytes()
    old_operations = copy.deepcopy(env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]["operations"])
    reached = []

    def race(accounting, *args, **kwargs):
        claim = kwargs.get("ordinary_claim")
        if claim is not None and not reached:
            reached.append(True)
            if change == "proof":
                store = AdjudicationContextStore(pr_processor._adjudication_context_store_path())
                ledger = AdjudicationLedger.loads(claim.proof_json, proof_only=True)
                ledger.retire("Independent source changed before atomic claim")
                store.save_pair(ledger, claim.proof_json)
            elif change == "owner":
                env.slots.record_implementation_pr(env.owner, PR + 100)
            elif change == "generation":
                from auto_coder.pr_review_cycle import PrReviewCycleRepository

                cycle = PrReviewCycleRepository(REPO)
                cycle.mark_closed(PR)
                cycle.mark_reopened(PR)
            elif change == "native":
                rows = json.loads(path.read_bytes())
                next(iter(rows.values()))["accepted_at"] = 1.0
                path.write_text(json.dumps(rows))
            else:
                env.new.comments[0].body += "\nPhysical source changed after the final live check"
        return original(accounting, *args, **kwargs)

    monkeypatch.setattr(CodexWorkAccounting, "register", race)
    assert not env.run((env.old, env.new)).delivered
    assert reached == [True]
    assert len(env.posts) == 1
    after = env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]
    assert {key: after["operations"][key] for key in old_operations} == old_operations
    if change == "physical-source":
        assert after["ordinary_prepared_attempts"][proposal.birth_id]["proposal_revision"] == proposal.revision
    else:
        assert not after.get("ordinary_prepared_attempts")
    if change != "native":
        assert path.read_bytes() == initial
    for _restart in range(2):
        env.run((env.old, env.new))
    assert len(env.posts) == 1


@pytest.mark.parametrize("failure", ["before-native-reservation", "accepted-receipt-loss"])
def test_claim_survives_interruption_and_receipt_loss_without_replay(prospective, monkeypatch, failure):
    from auto_coder import codex_cloud_client as client

    env = prospective
    proposal = prepare(env)
    decide(env, monkeypatch)
    path = _codex_followup_state_path(REPO)
    before = json.loads(path.read_bytes())
    save = client._save_pending_followups
    saves = []

    def fail_save(*args, **kwargs):
        saves.append(True)
        if (failure == "before-native-reservation" and len(saves) == 1) or (failure == "accepted-receipt-loss" and len(saves) == 2):
            raise OSError("Captured receipt storage interruption")
        return save(*args, **kwargs)

    def accepted(url, *, headers, json, timeout):
        env.posts.append(json)
        return httpx.Response(200, request=httpx.Request("POST", url))

    with monkeypatch.context() as failing:
        failing.setattr(client, "_save_pending_followups", fail_save)
        failing.setattr("auto_coder.codex_wham_client.httpx.post", accepted)
        assert not env.run((env.old, env.new)).delivered
    accounting = env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]
    assert accounting["ordinary_prepared_attempts"][proposal.birth_id]["proposal_revision"] == proposal.revision
    after = json.loads(path.read_bytes())
    assert {key: after[key] for key in before} == before
    expected_posts = 1 if failure == "before-native-reservation" else 2
    assert len(env.posts) == expected_posts
    for _restart in range(2):
        env.run((env.old, env.new))
    assert len(env.posts) == expected_posts


@pytest.mark.parametrize("route", ["no-claim", "typed-no-proof", "altered-wire"])
def test_direct_native_sender_bool_cannot_bypass_pair_or_frozen_wire(prospective, monkeypatch, route):
    from auto_coder.ordinary_pair_admission import OrdinaryPreparedClaim
    from auto_coder.pr_repair import ExistingPrRepairTarget

    env = prospective
    proposal = prepare(env)
    if route == "altered-wire":
        decide(env, monkeypatch)
    request = proposal.validate()
    claim = OrdinaryPreparedClaim(proposal.birth_id, proposal.revision, digest(pair_context(REPO, PR, 110)))
    origin = pr_processor._resolve_cloud_task_origin(REPO, env.live, env.github).origin
    before = _codex_followup_state_path(REPO).read_bytes()
    target = ExistingPrRepairTarget(**json.loads(proposal.target_json))
    with pr_processor._pr_automation_client_scope(env.github):
        try:
            outcome = origin.client.send_existing_pr_followup(
                TASK, proposal.message + ("\nChanged scope" if route == "altered-wire" else ""), target, tuple(member.logical_identity for member in request.members), ordinary_request=request, final_authority_check=lambda: True, **({"ordinary_prepared": claim} if route != "no-claim" else {})
            )
        except Exception as exc:
            from auto_coder.codex_work_fence import CodexWorkAuthorityRefused

            assert isinstance(exc, CodexWorkAuthorityRefused)
        else:
            assert not outcome
    assert len(env.posts) == 1
    assert _codex_followup_state_path(REPO).read_bytes() == before


@pytest.mark.parametrize("change", ["native", "generation", "adoption"])
def test_cas_rechecks_local_evidence_after_waiting_for_native_proof(prospective, monkeypatch, change):
    env = prospective
    proposal = prepare(env)
    decide(env, monkeypatch)
    original = AdjudicationContextStore.pair_reservation_fence
    reached = []

    @contextmanager
    def changed_after_acquisition(store, *args):
        with original(store, *args):
            reached.append(True)
            if change == "native":
                path = _codex_followup_state_path(REPO)
                rows = json.loads(path.read_bytes())
                next(iter(rows.values()))["accepted_at"] = 2.0
                path.write_text(json.dumps(rows))
            elif change == "generation":
                from auto_coder.pr_review_cycle import PrReviewCycleRepository

                cycle = PrReviewCycleRepository(REPO)
                cycle.mark_closed(PR)
                cycle.mark_reopened(PR)
            else:
                from auto_coder.specification_work_state import WorkStateStore

                with WorkStateStore()._transaction(write=True) as db:
                    db.execute("UPDATE work SET adoption='missing-adoption' WHERE repo=? AND issue=9", (REPO,))
            yield

    monkeypatch.setattr(AdjudicationContextStore, "pair_reservation_fence", changed_after_acquisition)
    assert not env.run((env.old, env.new)).delivered
    assert reached == [True]
    assert len(env.posts) == 1
    assert proposal.birth_id not in env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD].get("ordinary_prepared_attempts", {})


def test_conflicting_current_canonical_custody_cannot_be_overwritten(prospective, monkeypatch):
    from dataclasses import replace

    env = prospective
    proposal = prepare(env)
    decide(env, monkeypatch)
    check = fresh_preparation(proposal, env.github)
    conflicting = replace(check.bundle, created_at="Conflicting existing immutable bundle")
    env.ledger.record_repair_bundle(conflicting, rendered_payload=proposal.rendered_scope)
    before = _codex_followup_state_path(REPO).read_bytes()
    assert not env.run((env.old, env.new)).delivered
    assert len(env.posts) == 1
    assert env.ledger.get_repair_bundle(conflicting.bundle_id) == conflicting
    assert _codex_followup_state_path(REPO).read_bytes() == before


def test_no_qualified_native_hint_keeps_repeated_controller_polls_private_noops(prospective, monkeypatch):
    from auto_coder import ordinary_pair_admission

    env = prospective
    prepare(env)
    native = _codex_followup_state_path(REPO).read_bytes()
    owner = env.slots.storage_path.read_bytes()

    def no_history_poll(*_args, **_kwargs):
        pytest.fail("A poll without an independent native verdict reread optional pair history")

    monkeypatch.setattr(ordinary_pair_admission, "read_prepared", no_history_poll)
    for _poll in range(2):
        assert not env.run((env.old, env.new)).delivered
    env.new.comments[0].body += "\nStale later source"
    env.live["base"]["sha"] = "c" * 40
    for _poll in range(2):
        assert not env.run((env.old, env.new)).delivered
    assert len(env.posts) == 1
    assert _codex_followup_state_path(REPO).read_bytes() == native
    assert env.slots.storage_path.read_bytes() == owner


@pytest.mark.parametrize("foreign_change", ["unchanged", "rotated-owner"])
def test_foreign_native_subject_is_reproved_at_final_claim_without_foreign_owner_lock(prospective, monkeypatch, foreign_change):
    from unittest.mock import MagicMock

    from auto_coder import codex_cloud_client
    from auto_coder.cloud_run import CloudRun, CloudRunRepository
    from auto_coder.codex_cloud_client import CodexCloudClient
    from auto_coder.codex_pr_attribution import CodexPrAttributionRepository, resolve_codex_pr_origin
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.pr_repair import ExistingPrRepairTarget, build_existing_pr_repair_prompt
    from tests.issue_execution_support import admitted_cloud_publication

    env = prospective
    foreign_owner = ImplementationOwner("issue", 10)
    slots = ImplementationSlotRepository(REPO, 2)
    assert slots.reserve(foreign_owner)
    incarnation = slots.establish_incarnation(foreign_owner)
    CodexWorkAccounting(slots).initialize_fresh(foreign_owner, incarnation)
    assert slots.record_implementation_pr(foreign_owner, PR + 1)
    assert resolve_codex_pr_origin(REPO, env.live, CloudRunRepository(REPO), CodexPrAttributionRepository(REPO)).origin is not None
    foreign_data = copy.deepcopy(env.live)
    foreign_data.update(number=PR + 1, body="Fixes #10")
    foreign_data["head"].update(ref="foreign-branch", sha="c" * 40)
    foreign = MagicMock()
    foreign_task = "task_e_foreign"
    foreign_run = CloudRun(REPO, 10, 1, "codex-cloud", task_id=foreign_task, backend_name="codex-cloud", launch_identity="launch-10", publication_head_repository=REPO, publication_head_ref="foreign-branch", pull_request_numbers=[PR + 1])
    # The fixture's captured constructor supplies the real native sender adapter.
    wham = codex_cloud_client.CodexWhamClient()
    wham.resolve_latest_assistant_turn.side_effect = lambda task: task + "~assttrn_1"
    with monkeypatch.context() as foreign_setup:
        admitted_cloud_publication(foreign_setup, foreign, foreign_data, foreign_run)
        foreign.get_pull_request_metadata_strict.return_value = foreign_data
        assert resolve_codex_pr_origin(REPO, foreign_data, CloudRunRepository(REPO), CodexPrAttributionRepository(REPO)).origin is not None
        target = ExistingPrRepairTarget(REPO, PR + 1, "foreign-branch", "main", "c" * 40)
        message = build_existing_pr_repair_prompt(target, "Existing authorized foreign correction", github_client=foreign)
        assert not CodexCloudClient(repo_name=REPO).send_existing_pr_followup(foreign_task, message, target, ("foreign-scope",), github=foreign)
    assert len(env.posts) == 2
    proposal = prepare(env)
    decide(env, monkeypatch)
    native = json.loads(_codex_followup_state_path(REPO).read_bytes())
    foreign_before = copy.deepcopy(slots._read()[foreign_owner.key])
    serialize = ImplementationSlotRepository.serialize
    register = CodexWorkAccounting.register

    @contextmanager
    def current_owner_only(repository, owner, *args, **kwargs):
        assert owner != foreign_owner, "Another owner lock was acquired during ordinary pair admission"
        with serialize(repository, owner, *args, **kwargs):
            yield

    def rotate_before_claim(accounting, *args, **kwargs):
        if kwargs.get("ordinary_claim") is not None:
            with slots._state_lock():
                records = slots._read()
                records[foreign_owner.key]["incarnation"] = "rotated-foreign"
                slots._write(records)
        return register(accounting, *args, **kwargs)

    monkeypatch.setattr(ImplementationSlotRepository, "serialize", current_owner_only)
    if foreign_change == "rotated-owner":
        monkeypatch.setattr(CodexWorkAccounting, "register", rotate_before_claim)
    env.run((env.old, env.new))
    assert len(env.posts) == (3 if foreign_change == "unchanged" else 2)
    after = json.loads(_codex_followup_state_path(REPO).read_bytes())
    assert {key: after[key] for key in native} == native
    if foreign_change == "unchanged":
        assert slots._read()[foreign_owner.key] == foreign_before
        assert env.posts[-1]["input_items"][0]["content"][0]["text"] == proposal.prepared_task


def test_native_proof_replacement_waits_until_atomic_owner_write(prospective, monkeypatch):
    import threading
    from concurrent.futures import TimeoutError

    from auto_coder.implementation_slots import ImplementationSlotRepository
    from auto_coder.review_adjudication import AdjudicationLedger

    env = prospective
    proposal = prepare(env)
    decide(env, monkeypatch)
    authority = require_ordinary_pair(proposal, env.github)
    started = threading.Event()
    writer_store = AdjudicationContextStore(pr_processor._adjudication_context_store_path())
    futures = []
    write = ImplementationSlotRepository._write

    def replace_proof():
        ledger = AdjudicationLedger.loads(authority.proof_json, proof_only=True)
        ledger.retire("Replaced after linearized reservation")
        started.set()
        writer_store.save_pair(ledger, authority.proof_json)

    with ThreadPoolExecutor(max_workers=1) as writer:

        def observed_write(slots, owners):
            if owners[env.owner.key].get(CodexWorkAccounting._FIELD, {}).get("ordinary_prepared_attempts") and not futures:
                futures.append(writer.submit(replace_proof))
                assert started.wait(5)
                with pytest.raises(TimeoutError):
                    futures[0].result(timeout=0.1)
            return write(slots, owners)

        monkeypatch.setattr(ImplementationSlotRepository, "_write", observed_write)
        env.run((env.old, env.new))
        assert len(futures) == 1
        futures[0].result(timeout=10)
    assert len(env.posts) == 2
    assert env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]["ordinary_prepared_attempts"][proposal.birth_id]["scope_sha256"] == authority.scope_sha256


@pytest.mark.usefixtures("_use_real_sleep")
@pytest.mark.timeout(30)
def test_real_owner_lock_wait_revokes_edited_independent_native_decision(prospective, monkeypatch):
    import multiprocessing
    import threading

    import auto_coder.runtime_locks as locks
    from auto_coder.codex_work_fence import CodexWorkFence
    from tests.test_scoped_final_authority import _hold_owner

    env = prospective
    proposal = prepare(env)
    comment = decide(env, monkeypatch)
    context = multiprocessing.get_context("spawn")
    acquired, release = context.Event(), context.Event()
    at_boundary, waiting = threading.Event(), threading.Event()
    holder = context.Process(target=_hold_owner, args=(str(env.slots.storage_path), acquired, release))
    execute, flock = CodexWorkFence.execute, locks.fcntl.flock

    def gated(fence, identity, send, *args, **kwargs):
        assert kwargs.get("ordinary_prepared") is not None
        at_boundary.set()
        assert acquired.wait(10)
        return execute(fence, identity, send, *args, **kwargs)

    def observed(fd, operation):
        try:
            return flock(fd, operation)
        except BlockingIOError:
            if acquired.is_set():
                waiting.set()
            raise

    monkeypatch.setattr(CodexWorkFence, "execute", gated)
    monkeypatch.setattr(locks.fcntl, "flock", observed)
    native = _codex_followup_state_path(REPO).read_bytes()
    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(env.run, (env.old, env.new))
        try:
            assert at_boundary.wait(10)
            holder.start()
            assert acquired.wait(10)
            assert waiting.wait(10), "Native ordinary admission did not contend on the actual owner lock"
            comment.body += "\nIndependent source edited while waiting"
            comment.updated_at = "2026-01-05T00:00:00Z"
            release.set()
            assert not future.result(timeout=10).delivered
        finally:
            release.set()
            if holder.pid is not None:
                holder.join(10)
                if holder.is_alive():
                    holder.terminate()
                    holder.join(5)
                assert holder.exitcode == 0
    assert len(env.posts) == 1
    assert _codex_followup_state_path(REPO).read_bytes() == native
    assert proposal.birth_id not in env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD].get("ordinary_prepared_attempts", {})
