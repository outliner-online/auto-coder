"""Phase-one ordinary births use the real publisher, store and reservation fence."""

import copy
import json
import multiprocessing
from dataclasses import replace

import httpx
import pytest

from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.codex_cloud_client import _codex_followup_state_path
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.github_app_reviewer import GitHubAppReviewer
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.ordinary_source_birth import FIELD
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_ordinary_repair_provenance import canonical  # noqa: F401
from tests.test_scoped_review_followup import PR, REPO, TASK


def _competing_reservation(storage_path, incarnation, waiting, finished):
    from pathlib import Path

    import auto_coder.runtime_locks as locks

    original = locks.fcntl.flock

    def observe(fd, operation):
        try:
            return original(fd, operation)
        except BlockingIOError:
            waiting.set()
            raise

    locks.fcntl.flock = observe
    slots = ImplementationSlotRepository(REPO, 1, storage_path=Path(storage_path))
    CodexWorkAccounting(slots).register(ImplementationOwner("issue", 9), incarnation, logical_operation_id="competing-process", kind="repair", source_request_id="generic-repair", task_id=TASK)
    finished.set()


def births():
    slots = ImplementationSlotRepository(REPO, 1)
    record = slots._read().get(ImplementationOwner("issue", 9).key, {})
    return copy.deepcopy(record.get(CodexWorkAccounting._FIELD, {}).get(FIELD, {}))


def reserve(incarnation, operation="parallel", provenance=None):
    slots = ImplementationSlotRepository(REPO, 1)
    return CodexWorkAccounting(slots).register(
        ImplementationOwner("issue", 9),
        incarnation,
        logical_operation_id=operation,
        kind="follow-up",
        source_request_id=",".join(provenance.logical_identities) if provenance else operation,
        causal_baseline=TASK + "~assttrn_1",
        task_id=TASK,
        send_provenance=provenance,
    )


@pytest.fixture
def publisher_birth(ordinary, monkeypatch, request):
    """Only controlled transport is replaced; no birth/receipt/authority is seeded."""
    control = getattr(request, "param", "valid")
    original_publish = GitHubAppReviewer.publish
    original_request = GitHubAppReviewer._request
    observations = []
    competitors = []
    _run, _old, _new, _wham, github, incarnation = ordinary
    original_intent = CanonicalPRBlockerLedger.record_publication_intent

    def intent(ledger, *args, **kwargs):
        if control == "intent-won-by-other" and kwargs.get("require_new"):
            original_intent(ledger, *args, **{key: value for key, value in kwargs.items() if key != "require_new"})
        retained = original_intent(ledger, *args, **kwargs)
        if control == "competing-process":
            context = multiprocessing.get_context("spawn")
            waiting, finished = context.Event(), context.Event()
            process = context.Process(target=_competing_reservation, args=(str(ImplementationSlotRepository(REPO, 1).storage_path), incarnation, waiting, finished))
            competitors.append((process, finished))
            process.start()
            assert waiting.wait(10), "Reservation did not contend on the enrollment lock"
            assert not finished.is_set()
        return retained

    def publish(self, repo, pr, head, result, **kwargs):
        if control != "missing-contract":
            result.correction_reference_context = replace(result.correction_reference_context, requirement_manifest_identity="accepted-contract-v1")
        if control == "prior-wildcard":
            reserve(incarnation, "earlier-wildcard")
        elif control == "settled-before-birth":
            from auto_coder.codex_work_accounting import CodexWorkPhase

            reserve(incarnation, "settled-generic")
            accounting = CodexWorkAccounting(ImplementationSlotRepository(REPO, 1))
            accounting.transition(
                ImplementationOwner("issue", 9),
                incarnation,
                "settled-generic",
                CodexWorkPhase.SETTLED,
                evidence_id="complete-generic",
                evidence_causal_baseline=TASK + "~assttrn_1",
                evidence_source_request_id="settled-generic",
                task_id=TASK,
                execution_complete=True,
                publication_complete=True,
                tracking_complete=True,
            )
        if control == "missing-owner":
            from auto_coder.cloud_run import CloudRunRepository

            CloudRunRepository(REPO).storage_path.write_text("{}")
        elif control == "ambiguous-owner":
            from auto_coder.cloud_run import CloudRunRepository

            runs = CloudRunRepository(REPO)
            duplicate = replace(runs.list_all()[0], attempt=2, task_id="task_e_ambiguous")
            runs.save(duplicate)
        if control == "missing-accounting":
            slots = ImplementationSlotRepository(REPO, 1)
            with slots._state_lock():
                records = slots._read()
                for record in records.values():
                    record.pop(CodexWorkAccounting._FIELD, None)
                slots._write(records)
        elif control == "unaccounted-native":
            import hashlib

            path = _codex_followup_state_path(REPO)
            path.parent.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha256(f"{TASK}\0unaccounted".encode()).hexdigest()
            path.write_text(json.dumps({key: {"task_id": TASK, "logical_identity": "unaccounted", "message_fingerprint": "a" * 64, "pre_send_turn_id": TASK + "~assttrn_1", "status": "indeterminate"}}))
        return original_publish(self, repo, pr, head, result, **kwargs)

    def transport(self, method, route, token=None, **kwargs):
        if method == "POST" and route.endswith("/reviews"):
            if control == "competing-process":
                assert competitors[0][1].wait(10), "Reservation never completed after enrollment"
            before = births() if control != "missing-accounting" else {}
            observations.append(before)
            if control == "during-publication":
                reserve(incarnation)
            elif control == "lost-marker":
                slots = ImplementationSlotRepository(REPO, 1)
                with slots._state_lock():
                    records = slots._read()
                    for record in records.values():
                        record.get(CodexWorkAccounting._FIELD, {}).pop(FIELD, None)
                    slots._write(records)
            elif control == "changed-head":
                github.get_pull_request_metadata_strict.return_value["head"]["sha"] = "c" * 40
            elif control == "changed-launch":
                from auto_coder.cloud_run import CloudRunRepository

                runs = CloudRunRepository(REPO)
                run = runs.list_all()[0]
                run.launch_identity = "rotated-launch"
                runs.save(run)
            elif control == "changed-base":
                github.get_pull_request_metadata_strict.return_value["base"]["sha"] = "c" * 40
            elif control == "rotated-incarnation":
                slots = ImplementationSlotRepository(REPO, 1)
                with slots._state_lock():
                    records = slots._read()
                    records[ImplementationOwner("issue", 9).key]["incarnation"] = "rotated-incarnation"
                    slots._write(records)
            elif control == "reopened":
                from auto_coder.pr_review_cycle import PrReviewCycleRepository

                cycle = PrReviewCycleRepository(REPO)
                cycle.mark_closed(PR)
                cycle.mark_reopened(PR)
        return original_request(self, method, route, token, **kwargs)

    monkeypatch.setattr(GitHubAppReviewer, "publish", publish)
    monkeypatch.setattr(GitHubAppReviewer, "_request", transport)
    monkeypatch.setattr(CanonicalPRBlockerLedger, "record_publication_intent", intent)
    try:
        produced = request.getfixturevalue("canonical")
        yield produced, observations
    finally:
        for process, _finished in competitors:
            process.join(10)
            if process.is_alive():
                process.terminate()
                process.join(5)
            assert process.exitcode == 0


@pytest.mark.parametrize("response_lost", [False, True])
def test_birth_precedes_publication_and_atomic_reservation_precedes_captured_wire(publisher_birth, monkeypatch, response_lost):
    (run, old, new, wham, github, incarnation), observations = publisher_birth
    assert len(observations) == 1
    pending = observations[0]["ordinary-publication"]
    assert pending["seal"] is None and pending["coverage"] == {}
    row = births()["ordinary-publication"]
    assert row["coverage"] == {} and row["seal"] is not None
    assert len(row["seal"]["native_membership"]) == 2
    assert row["snapshot"]["context"]["requirement_manifest_identity"] == "accepted-contract-v1"
    assert row["snapshot"]["owner_incarnation"] == incarnation
    assert row["snapshot"]["launch_identity"] == "launch-9"
    original = wham.send_follow_up.side_effect
    original_post = httpx.post

    def provider_post(*args, **kwargs):
        response = original_post(*args, **kwargs)
        if response_lost:
            raise httpx.ReadTimeout("Controlled response loss after captured physical POST")
        return response

    monkeypatch.setattr("auto_coder.codex_wham_client.httpx.post", provider_post)

    def wire(**kwargs):
        covered = births()["ordinary-publication"]
        assert len(covered["coverage"]) == 1
        operation, claim = next(iter(covered["coverage"].items()))
        assert claim["prior"] is False and len(claim["native_membership"]) == 1
        records = json.loads(_codex_followup_state_path(REPO).read_text())
        assert {record["ordinary_provenance"]["operation_id"] for record in records.values()} == {operation}
        return original(**kwargs)

    wham.send_follow_up.side_effect = wire
    run((old,))
    assert len(github._ordinary_posts) == 1
    after = births()
    native = _codex_followup_state_path(REPO).read_bytes()
    for _restart in range(2):
        run((old, new))  # Existing mixed guard stays held; no admission added.
        assert births() == after
        assert _codex_followup_state_path(REPO).read_bytes() == native
    assert len(github._ordinary_posts) == 1
    assert after["ordinary-publication"]["snapshot"] == row["snapshot"]
    assert after["ordinary-publication"]["seal"] == row["seal"]


@pytest.mark.parametrize("publisher_birth", ["prior-wildcard", "during-publication"], indirect=True)
def test_prior_or_parallel_wildcard_never_leaves_a_fresh_birth(publisher_birth):
    (_run, _old, _new, _wham, github, _incarnation), observations = publisher_birth
    row = births()["ordinary-publication"]
    operation = "earlier-wildcard" if "earlier-wildcard" in row["coverage"] else "parallel"
    assert row["coverage"] == {operation: {"prior": operation == "earlier-wildcard", "native_membership": [], "task_id": TASK, "kind": "follow-up", "source_request_id": operation, "causal_baseline": TASK + "~assttrn_1", "fingerprint": None}}
    assert row["seal"] is not None
    assert github._ordinary_posts == []
    assert observations[0]["ordinary-publication"]["seal"] is None


@pytest.mark.parametrize("publisher_birth", ["missing-contract", "missing-accounting", "lost-marker", "unaccounted-native", "missing-owner", "ambiguous-owner", "intent-won-by-other"], indirect=True)
def test_legacy_partial_or_lost_birth_is_never_enrolled_by_recovery(publisher_birth):
    (_run, _old, _new, _wham, github, _incarnation), _observations = publisher_birth
    assert births() == {}
    publisher = github._ordinary_publisher
    ledger = CanonicalPRBlockerLedger()
    intent = ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    for _restart in range(2):
        assert publisher._recover_publication_intent(REPO, PR, intent.intent_id, intent.blocker_ids, "offline", ledger).success
        assert births() == {}
    assert github._ordinary_posts == []


@pytest.mark.usefixtures("_use_real_sleep")
@pytest.mark.parametrize("publisher_birth", ["competing-process"], indirect=True)
def test_actual_competing_reservation_waits_for_birth_and_consumes_before_publication(publisher_birth):
    (_run, _old, _new, _wham, github, _incarnation), observations = publisher_birth
    row = births()["ordinary-publication"]
    assert row["seal"] is not None
    assert row["coverage"] == {"competing-process": {"prior": False, "task_id": TASK, "kind": "repair", "source_request_id": "generic-repair", "causal_baseline": None, "native_membership": [], "fingerprint": None}}
    assert observations[0]["ordinary-publication"]["coverage"] == row["coverage"]
    assert github._ordinary_posts == []


def test_generic_registration_without_a_publication_does_not_create_births(ordinary):
    _run, _old, _new, wham, _github, incarnation = ordinary
    registration = reserve(incarnation)
    assert registration.created and not registration.send_authorized
    assert births() == {}
    assert all(FIELD not in record.get(CodexWorkAccounting._FIELD, {}) for record in ImplementationSlotRepository(REPO, 1)._read().values())
    wham.send_follow_up.assert_not_called()


def test_enrolled_task_with_missing_owner_has_no_untracked_sender_fallback(publisher_birth):
    from auto_coder.cloud_run import CloudRunRepository
    from auto_coder.codex_cloud_client import CodexCloudClient
    from auto_coder.strong_correction_scope import has_registered_task

    (_run, _old, _new, wham, github, _incarnation), _observations = publisher_birth
    assert has_registered_task(REPO, TASK)
    before = births()
    CloudRunRepository(REPO).storage_path.write_text("{}")
    assert CodexCloudClient(repo_name=REPO).send_followup(TASK, "Existing authorized ordinary correction", ("missing-owner-source",)) is False
    assert births() == before
    assert not _codex_followup_state_path(REPO).exists()
    wham.send_follow_up.assert_not_called()
    assert github._ordinary_posts == []


@pytest.mark.parametrize("publisher_birth", ["settled-before-birth"], indirect=True)
def test_existing_generic_force_cannot_bypass_birth_consumption(publisher_birth):
    from auto_coder.codex_work_fence import CodexWorkFence, CodexWorkIdentity

    (_run, _old, _new, _wham, github, incarnation), _observations = publisher_birth
    assert births()["ordinary-publication"]["coverage"] == {}
    slots = ImplementationSlotRepository(REPO, 1)
    accounting = CodexWorkAccounting(slots)
    before = accounting.snapshot(ImplementationOwner("issue", 9), incarnation).operations
    identity = CodexWorkIdentity(REPO, 9, incarnation, "settled-generic", "follow-up", "settled-generic", TASK, TASK + "~assttrn_1")

    def captured():
        assert set(births()["ordinary-publication"]["coverage"]) == {"settled-generic"}
        return "captured-local-effect"

    assert CodexWorkFence(accounting).execute(identity, captured, force=True) == "captured-local-effect"
    assert accounting.snapshot(ImplementationOwner("issue", 9), incarnation).operations == before
    consumed = births()
    reserve(incarnation, "settled-generic")
    assert births() == consumed
    assert github._ordinary_posts == []


@pytest.mark.parametrize("corruption", ["snapshot", "seal", "coverage"])
def test_corrupt_birth_vetoes_registration_without_partial_write(publisher_birth, corruption):
    (_run, _old, _new, _wham, github, incarnation), _observations = publisher_birth
    slots = ImplementationSlotRepository(REPO, 1)
    with slots._state_lock():
        records = slots._read()
        row = next(record for record in records.values() if record.get(CodexWorkAccounting._FIELD))[CodexWorkAccounting._FIELD][FIELD]["ordinary-publication"]
        if corruption == "snapshot":
            row["snapshot"]["head_ref"] = "forged-branch"
        elif corruption == "seal":
            row["seal"]["native_membership"] = []
        else:
            row["coverage"] = None
        slots._write(records)
    before = slots.storage_path.read_bytes()
    with pytest.raises(ValueError, match="Ordinary source (birth|seal) binding is corrupt"):
        reserve(incarnation)
    assert slots.storage_path.read_bytes() == before
    assert github._ordinary_posts == []


def test_known_disjoint_subject_keeps_birth_fresh_using_existing_subject_proof(publisher_birth, monkeypatch):
    from auto_coder.cloud_run import CloudRunRepository
    from auto_coder.codex_pr_attribution import CodexPrAttributionRepository, resolve_codex_pr_origin
    from auto_coder.codex_work_accounting import CodexSendProvenance
    from tests.test_codex_subject_separation import SECOND, SECOND_TASK, second_run

    (_run, _old, _new, _wham, github, incarnation), _observations = publisher_birth
    slots = ImplementationSlotRepository(REPO, 1)
    original = resolve_codex_pr_origin(REPO, github.get_pull_request_metadata_strict.return_value, CloudRunRepository(REPO), CodexPrAttributionRepository(REPO))
    assert original.origin is not None
    other = second_run()
    assert slots.record_implementation_pr(ImplementationOwner("issue", 9), SECOND)
    CloudRunRepository(REPO).save(other)
    metadata = {"number": SECOND, "body": "Fixes #9", "head": {"ref": "second-branch", "sha": "b" * 40, "repo": {"full_name": REPO}}, "base": {"ref": "main", "repo": {"full_name": REPO, "id": 3}}}
    resolved = resolve_codex_pr_origin(REPO, metadata, CloudRunRepository(REPO), CodexPrAttributionRepository(REPO))
    assert resolved.origin is not None
    before = births()
    provenance = CodexSendProvenance("a" * 64, ("other-subject",), SECOND, "b" * 40, "second-branch", "main")
    registration = CodexWorkAccounting(slots).register(ImplementationOwner("issue", 9), incarnation, logical_operation_id="other-subject", kind="follow-up", source_request_id="other-subject", task_id=SECOND_TASK, send_provenance=provenance)
    assert registration.created and not registration.send_authorized
    assert births() == before
    assert github._ordinary_posts == []


@pytest.mark.parametrize("publisher_birth", ["changed-head", "changed-base", "changed-launch", "rotated-incarnation", "reopened"], indirect=True)
def test_changed_target_or_owner_never_seals(publisher_birth):
    (_run, _old, _new, _wham, github, _incarnation), observations = publisher_birth
    assert observations[0]["ordinary-publication"]["seal"] is None
    row = births()["ordinary-publication"]
    assert row["seal"] is None
    assert "sealed_revision" not in row
    assert github._ordinary_posts == []
