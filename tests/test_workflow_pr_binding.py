import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from auto_coder.cloud_run import CloudRun, CloudRunRepository
from auto_coder.codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository, resolve_codex_pr_origin
from auto_coder.workflow_pr_binding import (
    WorkflowBindingDisposition,
    WorkflowPrBindingRepository,
    WorkflowPrMemberIdentity,
    WorkflowPrPurpose,
)


def _reserve(store, attempt, members=(10,), purpose=WorkflowPrPurpose.IMPLEMENTATION, successor_of=None):
    extra = {
        "implementation_repository": "owner/repo",
        "specification_repository": "owner/spec",
        "specification_branch": "planning",
    }
    if purpose is not WorkflowPrPurpose.IMPLEMENTATION:
        extra = {
            "implementation_repository": "owner/product",
            "specification_repository": "owner/repo",
            "specification_branch": "main",
            "family_issue": 9 if len(members) > 1 else None,
            "member_family_issues": tuple((member, 9) for member in members) if len(members) > 1 else (),
        }
    return store.reserve(
        target_branch="main",
        head_repository="owner/repo",
        head_ref=f"issue-{members[0]}-{attempt}",
        purpose=purpose,
        members=members,
        publication_attempt=attempt,
        successor_of=successor_of,
        **extra,
    )


def test_grouped_specification_is_atomic_and_non_closing_after_restart(tmp_path):
    path = tmp_path / "bindings.json"
    store = WorkflowPrBindingRepository("owner/repo", path)
    reserved = _reserve(store, "spec-1", (10, 11), WorkflowPrPurpose.SPECIFICATION)
    assert reserved.disposition is WorkflowBindingDisposition.RESERVED
    assert reserved.binding is not None
    assert reserved.binding.members == (10, 11)
    assert reserved.binding.implementation_repository == "owner/product"
    assert reserved.binding.specification_repository == "owner/repo"
    assert reserved.binding.family_issue == 9
    assert reserved.binding.member_family_issues == ((10, 9), (11, 9))
    assert reserved.binding.closing_members == ()

    confirmed = store.confirm(
        reserved.binding.binding_id,
        70,
        repository="owner/repo",
        target_branch="main",
        head_repository="owner/repo",
        head_ref="issue-10-spec-1",
    )
    assert confirmed.disposition is WorkflowBindingDisposition.CONFIRMED
    reopened = WorkflowPrBindingRepository("owner/repo", path)
    assert reopened.get_by_pr(70).binding == confirmed.binding
    assert reopened.get_active(11, WorkflowPrPurpose.SPECIFICATION).binding == confirmed.binding


def test_grouped_registration_rejects_mixed_authoritative_families_before_publication(tmp_path):
    created = []

    def publish_if_reserved(result):
        if result.disposition is WorkflowBindingDisposition.RESERVED:
            created.append(result.binding)

    valid_path = tmp_path / "valid.json"
    valid_store = WorkflowPrBindingRepository("owner/spec", valid_path)
    siblings = valid_store.reserve_grouped_specification(
        target_branch="planning",
        head_repository="owner/spec",
        head_ref="spec-family-9",
        selected_members=(
            WorkflowPrMemberIdentity("owner/product", 10, 9),
            WorkflowPrMemberIdentity("owner/product", 11, 9),
        ),
        publication_attempt="siblings",
        specification_repository="owner/spec",
        specification_branch="planning",
    )
    publish_if_reserved(siblings)
    assert siblings.disposition is WorkflowBindingDisposition.RESERVED
    assert siblings.binding is not None
    assert siblings.binding.members == (10, 11)
    assert siblings.binding.member_family_issues == ((10, 9), (11, 9))
    assert WorkflowPrBindingRepository("owner/spec", valid_path).get_active(11, WorkflowPrPurpose.SPECIFICATION).binding == siblings.binding
    assert len(created) == 1

    mixed_path = tmp_path / "mixed.json"
    mixed_store = WorkflowPrBindingRepository("owner/spec", mixed_path)
    mixed = mixed_store.reserve_grouped_specification(
        target_branch="planning",
        head_repository="owner/spec",
        head_ref="spec-family-9-mixed",
        selected_members=(
            WorkflowPrMemberIdentity("owner/product", 10, 9),
            WorkflowPrMemberIdentity("owner/product", 70, 69),
        ),
        publication_attempt="mixed-families",
        specification_repository="owner/spec",
        specification_branch="planning",
    )
    publish_if_reserved(mixed)
    assert mixed.disposition is WorkflowBindingDisposition.CONFLICT
    assert "one attributable" in mixed.diagnostic
    assert not mixed_path.exists()
    assert mixed_store.get_active(10, WorkflowPrPurpose.SPECIFICATION).disposition is WorkflowBindingDisposition.NOT_FOUND
    assert mixed_store.get_active(70, WorkflowPrPurpose.SPECIFICATION).disposition is WorkflowBindingDisposition.NOT_FOUND
    assert len(created) == 1


def test_implementation_has_one_owner_and_conflicting_evidence_fails_closed(tmp_path):
    store = WorkflowPrBindingRepository("owner/repo", tmp_path / "bindings.json")
    with pytest.raises(ValueError, match="exactly one"):
        _reserve(store, "implementation-many", (10, 11))
    reserved = _reserve(store, "implementation-1")
    assert reserved.binding is not None
    assert reserved.binding.closing_members == (10,)
    conflict = store.confirm(
        reserved.binding.binding_id,
        71,
        repository="owner/repo",
        target_branch="release",
        head_repository="owner/repo",
        head_ref="issue-10-implementation-1",
    )
    assert conflict.disposition is WorkflowBindingDisposition.CONFLICT
    assert "contradicts" in conflict.diagnostic
    assert store.get_by_pr(71).disposition is WorkflowBindingDisposition.NOT_FOUND


def test_implementation_requires_and_persists_distinct_specification_pair(tmp_path):
    path = tmp_path / "bindings.json"
    store = WorkflowPrBindingRepository("owner/product", path)
    with pytest.raises(ValueError, match="specification repository pair"):
        store.reserve(
            target_branch="main",
            head_repository="owner/product",
            head_ref="issue-10",
            purpose=WorkflowPrPurpose.IMPLEMENTATION,
            members=(10,),
            publication_attempt="missing-pair",
            implementation_repository="owner/product",
        )
    with pytest.raises(ValueError, match="must be distinct"):
        store.reserve(
            target_branch="main",
            head_repository="owner/product",
            head_ref="issue-10",
            purpose=WorkflowPrPurpose.IMPLEMENTATION,
            members=(10,),
            publication_attempt="same-pair",
            implementation_repository="owner/product",
            specification_repository="owner/product",
            specification_branch="main",
        )

    reserved = store.reserve(
        target_branch="main",
        head_repository="owner/product",
        head_ref="issue-10",
        purpose=WorkflowPrPurpose.IMPLEMENTATION,
        members=(10,),
        publication_attempt="qualified",
        implementation_repository="owner/product",
        specification_repository="owner/spec",
        specification_branch="planning",
    )
    assert reserved.binding is not None
    reopened = WorkflowPrBindingRepository("owner/product", path).get_active(10, WorkflowPrPurpose.IMPLEMENTATION)
    assert reopened.binding is not None
    assert (
        reopened.binding.implementation_repository,
        reopened.binding.specification_repository,
        reopened.binding.specification_branch,
    ) == ("owner/product", "owner/spec", "planning")


def test_role_targets_and_qualified_group_ownership_are_enforced(tmp_path):
    specification = WorkflowPrBindingRepository("owner/spec", tmp_path / "bindings.json")
    with pytest.raises(ValueError, match="tracking family"):
        specification.reserve(
            target_branch="planning",
            head_repository="owner/spec",
            head_ref="spec-10",
            purpose=WorkflowPrPurpose.SPECIFICATION,
            members=(10, 11),
            publication_attempt="bad-family",
            implementation_repository="owner/product",
            specification_repository="owner/spec",
            specification_branch="planning",
        )
    with pytest.raises(ValueError, match="authoritative evidence"):
        specification.reserve(
            target_branch="planning",
            head_repository="owner/spec",
            head_ref="spec-10",
            purpose=WorkflowPrPurpose.SPECIFICATION,
            members=(10, 11),
            publication_attempt="mixed-family",
            implementation_repository="owner/product",
            specification_repository="owner/spec",
            specification_branch="planning",
            family_issue=9,
            member_family_issues=((10, 9), (11, 8)),
        )
    with pytest.raises(ValueError, match="exactly one"):
        specification.reserve(
            target_branch="planning",
            head_repository="owner/spec",
            head_ref="cleanup-10",
            purpose=WorkflowPrPurpose.CANCELLATION_CLEANUP,
            members=(10, 11),
            publication_attempt="bad-cleanup",
            implementation_repository="owner/product",
            specification_repository="owner/spec",
            specification_branch="planning",
        )


def test_concurrent_group_member_reservations_have_one_winner(tmp_path):
    path = tmp_path / "bindings.json"

    def contender(attempt, members):
        return _reserve(WorkflowPrBindingRepository("owner/repo", path), attempt, members, WorkflowPrPurpose.SPECIFICATION)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(lambda args: contender(*args), (("a", (10, 11)), ("b", (11, 12)))))
    assert sorted(result.disposition for result in results) == [
        WorkflowBindingDisposition.CONFLICT,
        WorkflowBindingDisposition.RESERVED,
    ]
    winner = next(result.binding for result in results if result.disposition is WorkflowBindingDisposition.RESERVED)
    assert winner is not None
    loser_unique_member = 12 if winner.members == (10, 11) else 10
    assert WorkflowPrBindingRepository("owner/repo", path).get_active(loser_unique_member, WorkflowPrPurpose.SPECIFICATION).disposition is WorkflowBindingDisposition.NOT_FOUND


def test_specification_member_collision_is_global_across_pr_repositories(tmp_path, monkeypatch):
    monkeypatch.setattr("auto_coder.workflow_pr_binding.Path.home", lambda: tmp_path)
    first_store = WorkflowPrBindingRepository("owner/spec-a")
    second_store = WorkflowPrBindingRepository("owner/spec-b")
    first = first_store.reserve(
        target_branch="planning-a",
        head_repository="owner/spec-a",
        head_ref="spec-10-a",
        purpose=WorkflowPrPurpose.SPECIFICATION,
        members=(10,),
        publication_attempt="spec-a-attempt",
        implementation_repository="owner/product",
        specification_repository="owner/spec-a",
        specification_branch="planning-a",
    )
    second = second_store.reserve(
        target_branch="planning-b",
        head_repository="owner/spec-b",
        head_ref="spec-10-b",
        purpose=WorkflowPrPurpose.SPECIFICATION,
        members=(10,),
        publication_attempt="spec-b-attempt",
        implementation_repository="owner/product",
        specification_repository="owner/spec-b",
        specification_branch="planning-b",
    )

    assert first.disposition is WorkflowBindingDisposition.RESERVED
    assert second.disposition is WorkflowBindingDisposition.CONFLICT
    assert "another PR repository" in second.diagnostic
    assert not second_store.path.exists()
    reopened = WorkflowPrBindingRepository("owner/spec-a")
    assert reopened.get_active(10, WorkflowPrPurpose.SPECIFICATION).binding == first.binding


def test_active_lookup_keeps_equal_issue_numbers_in_different_implementation_repositories_distinct(tmp_path):
    path = tmp_path / "bindings.json"
    claims = tmp_path / "claims.json"
    store = WorkflowPrBindingRepository("owner/spec", path, claims)

    reservations = {}
    for suffix in ("a", "b"):
        implementation_repository = f"owner/product-{suffix}"
        reservations[implementation_repository] = store.reserve(
            target_branch="planning",
            head_repository="owner/spec",
            head_ref=f"spec-product-{suffix}-10",
            purpose=WorkflowPrPurpose.SPECIFICATION,
            members=(10,),
            publication_attempt=f"spec-product-{suffix}-10",
            implementation_repository=implementation_repository,
            specification_repository="owner/spec",
            specification_branch="planning",
        )
        assert reservations[implementation_repository].disposition is WorkflowBindingDisposition.RESERVED

    reopened = WorkflowPrBindingRepository("owner/spec", path, claims)
    assert reopened.get_active(10, WorkflowPrPurpose.SPECIFICATION).disposition is WorkflowBindingDisposition.CONFLICT
    for implementation_repository, reservation in reservations.items():
        qualified = reopened.get_active(
            10,
            WorkflowPrPurpose.SPECIFICATION,
            implementation_repository=implementation_repository,
        )
        assert qualified.binding == reservation.binding


def test_reservation_replay_reclaims_same_attempt_after_binding_write_failure(tmp_path, monkeypatch):
    path = tmp_path / "bindings.json"
    claims = tmp_path / "claims.json"
    store = WorkflowPrBindingRepository("owner/repo", path, claims)

    def interrupt_binding_write(_value):
        raise OSError("binding ledger write interrupted")

    monkeypatch.setattr(store, "_write", interrupt_binding_write)
    interrupted = _reserve(store, "send-1")
    assert interrupted.disposition is WorkflowBindingDisposition.UNAVAILABLE
    orphan_claim = next(iter(json.loads(claims.read_text(encoding="utf-8"))["claims"].values()))

    reopened = WorkflowPrBindingRepository("owner/repo", path, claims)
    assert reopened.get_active(10, WorkflowPrPurpose.IMPLEMENTATION).disposition is WorkflowBindingDisposition.NOT_FOUND
    replay = _reserve(reopened, "send-1")
    assert replay.disposition is WorkflowBindingDisposition.RESERVED
    assert replay.binding is not None
    recovered_claims = json.loads(claims.read_text(encoding="utf-8"))["claims"]
    assert tuple(recovered_claims.values()) == (
        {
            "binding_id": replay.binding.binding_id,
            "publication_attempt": "send-1",
            "repository": "owner/repo",
        },
    )
    assert replay.binding.binding_id != orphan_claim["binding_id"]
    assert _reserve(reopened, "send-1") == replay
    assert _reserve(reopened, "send-2").disposition is WorkflowBindingDisposition.CONFLICT


def test_retired_binding_is_traceable_and_explicit_successor_can_replace_it(tmp_path):
    store = WorkflowPrBindingRepository("owner/repo", tmp_path / "bindings.json")
    first = _reserve(store, "first")
    assert first.binding is not None
    confirmed = store.confirm(first.binding.binding_id, 80, repository="owner/repo", target_branch="main", head_repository="owner/repo", head_ref="issue-10-first")
    assert confirmed.disposition is WorkflowBindingDisposition.CONFIRMED
    assert store.retire(first.binding.binding_id, require_unpublished=True).disposition is WorkflowBindingDisposition.CONFLICT
    assert store.get_by_pr(80).binding == confirmed.binding
    retired = store.retire(first.binding.binding_id, superseded=True)
    assert retired.binding is not None and retired.binding.state == "superseded"

    successor = _reserve(store, "second", successor_of=first.binding.binding_id)
    assert successor.disposition is WorkflowBindingDisposition.RESERVED
    assert successor.binding is not None and successor.binding.successor_of == first.binding.binding_id
    assert store.get_by_pr(80).binding == retired.binding
    assert store.get_active(10, WorkflowPrPurpose.IMPLEMENTATION).binding == successor.binding


def test_retirement_replay_releases_claim_after_interrupted_claim_write(tmp_path, monkeypatch):
    path = tmp_path / "bindings.json"
    claims = tmp_path / "claims.json"
    store = WorkflowPrBindingRepository("owner/repo", path, claims)
    first = _reserve(store, "first")
    assert first.binding is not None
    confirmed = store.confirm(first.binding.binding_id, 80, repository="owner/repo", target_branch="main", head_repository="owner/repo", head_ref="issue-10-first")
    assert confirmed.disposition is WorkflowBindingDisposition.CONFIRMED

    def interrupt_claim_release(_value):
        raise OSError("claim ledger write interrupted")

    monkeypatch.setattr(store, "_write_member_claims", interrupt_claim_release)
    interrupted = store.retire(first.binding.binding_id, superseded=True)
    assert interrupted.disposition is WorkflowBindingDisposition.UNAVAILABLE

    reopened = WorkflowPrBindingRepository("owner/repo", path, claims)
    retained = reopened.get_by_pr(80)
    assert retained.binding is not None and retained.binding.state == "superseded"
    replay = reopened.retire(first.binding.binding_id, superseded=True)
    assert replay.disposition is WorkflowBindingDisposition.CONFIRMED
    assert replay.binding == retained.binding
    assert json.loads(claims.read_text(encoding="utf-8"))["claims"] == {}

    successor = _reserve(reopened, "second", successor_of=first.binding.binding_id)
    assert successor.disposition is WorkflowBindingDisposition.RESERVED
    assert successor.binding is not None and successor.binding.successor_of == first.binding.binding_id
    assert reopened.get_by_pr(80).binding == retained.binding
    assert reopened.get_active(10, WorkflowPrPurpose.IMPLEMENTATION).binding == successor.binding


def test_unknown_create_outcome_reuses_attempt_and_blocks_another_create(tmp_path):
    store = WorkflowPrBindingRepository("owner/repo", tmp_path / "bindings.json")
    first = _reserve(store, "send-1")
    replay = _reserve(store, "send-1")
    unrelated_retry = _reserve(store, "send-2")
    assert replay == first
    assert unrelated_retry.disposition is WorkflowBindingDisposition.CONFLICT
    assert unrelated_retry.binding == first.binding


def test_cloud_publication_reconciles_role_before_attribution(tmp_path, monkeypatch):
    monkeypatch.setattr("auto_coder.workflow_pr_binding.Path.home", lambda: tmp_path)
    run = CloudRun(
        repo_name="owner/repo",
        issue_number=10,
        attempt=2,
        provider="codex-cloud",
        task_id="task_e_RoleAware",
        backend_name="codex",
        base_branch="main",
        launch_identity="launch-2",
        publication_head_repository="owner/repo",
        publication_head_ref="issue-10-attempt-2-codex-cloud",
        specification_repository="owner/spec",
        specification_branch="planning",
    )
    from tests.issue_execution_support import admitted_cloud_run

    _, run = admitted_cloud_run(run, monkeypatch=monkeypatch)
    runs = CloudRunRepository("owner/repo", tmp_path / "runs.json")
    assert runs.save(run)
    result = resolve_codex_pr_origin(
        "owner/repo",
        {
            "number": 91,
            "body": "Closes #10",
            "head": {"ref": run.publication_head_ref, "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
        },
        runs,
        CodexPrAttributionRepository("owner/repo", tmp_path / "attribution.json"),
    )
    assert result.disposition is AttributionDisposition.VERIFIED
    role = WorkflowPrBindingRepository("owner/repo").get_by_pr(91)
    assert role.disposition is WorkflowBindingDisposition.CONFIRMED
    assert role.binding is not None
    assert role.binding.implementation_adoption == run.adoption_id != ""
    assert (role.binding.purpose, role.binding.members, role.binding.closing_members) == ("implementation", (10,), (10,))


def test_cloud_reconciliation_rejects_retargeted_pr_and_recovers_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr("auto_coder.workflow_pr_binding.Path.home", lambda: tmp_path)
    run = CloudRun(
        repo_name="owner/repo",
        issue_number=11,
        attempt=3,
        provider="codex-cloud",
        task_id="task_e_Retargeted",
        backend_name="codex",
        base_branch="main",
        launch_identity="launch-3",
        publication_head_repository="owner/repo",
        publication_head_ref="issue-11-attempt-3-codex-cloud",
        specification_repository="owner/spec",
        specification_branch="planning",
    )
    runs_path = tmp_path / "runs.json"
    attribution_path = tmp_path / "attribution.json"
    from tests.issue_execution_support import admitted_cloud_run

    _, run = admitted_cloud_run(run, monkeypatch=monkeypatch)
    runs = CloudRunRepository("owner/repo", runs_path)
    assert runs.save(run)
    pr = {
        "number": 92,
        "body": "Closes #11\n\nhttps://chatgpt.com/remote/task_e_Retargeted",
        "head": {"ref": run.publication_head_ref, "repo": {"full_name": "owner/repo"}},
        "base": {"ref": "release", "repo": {"full_name": "owner/repo"}},
    }

    incomplete = dict(pr)
    incomplete.pop("base")
    unavailable = resolve_codex_pr_origin(
        "owner/repo",
        incomplete,
        runs,
        CodexPrAttributionRepository("owner/repo", attribution_path),
    )
    assert unavailable.disposition is AttributionDisposition.UNAVAILABLE
    assert "coordinates are unavailable" in unavailable.boundary
    assert WorkflowPrBindingRepository("owner/repo").get_by_pr(92).disposition is WorkflowBindingDisposition.NOT_FOUND

    rejected = resolve_codex_pr_origin(
        "owner/repo",
        pr,
        runs,
        CodexPrAttributionRepository("owner/repo", attribution_path),
    )
    assert rejected.disposition is AttributionDisposition.CONFLICT
    assert "contradicts" in rejected.boundary
    assert CodexPrAttributionRepository("owner/repo", attribution_path).get(92).disposition is AttributionDisposition.UNRESOLVED
    ledger = WorkflowPrBindingRepository("owner/repo")
    assert ledger.get_by_pr(92).disposition is WorkflowBindingDisposition.NOT_FOUND
    reserved = ledger.get_active(11, WorkflowPrPurpose.IMPLEMENTATION)
    assert reserved.disposition is WorkflowBindingDisposition.RESERVED

    # A restarted reconciler sees the same durable reservation.  Only a fresh
    # authoritative snapshot matching its original base can confirm ownership.
    pr["base"] = {"ref": "main", "repo": {"full_name": "owner/repo"}}
    recovered = resolve_codex_pr_origin(
        "owner/repo",
        pr,
        CloudRunRepository("owner/repo", runs_path),
        CodexPrAttributionRepository("owner/repo", attribution_path),
    )
    assert recovered.disposition is AttributionDisposition.VERIFIED
    assert WorkflowPrBindingRepository("owner/repo").get_by_pr(92).disposition is WorkflowBindingDisposition.CONFIRMED


@pytest.mark.parametrize("adoption", ["", "original"])
def test_confirmation_preserves_publication_adoption_across_restart(tmp_path, adoption):
    path = tmp_path / "roles.json"
    ledger = WorkflowPrBindingRepository("owner/repo", path)
    role = _reserve(ledger, "launch").binding
    coordinates = dict(repository=role.repository, target_branch=role.target_branch, head_repository=role.head_repository, head_ref=role.head_ref)
    result = ledger.confirm(role.binding_id, 91, **coordinates, implementation_adoption=adoption)
    assert result.disposition is WorkflowBindingDisposition.CONFIRMED
    assert result.binding.implementation_adoption == adoption
    before = path.read_bytes()
    restarted = WorkflowPrBindingRepository("owner/repo", path)
    assert restarted.get_by_pr(91) == result
    replay = restarted.confirm(role.binding_id, 91, **coordinates, implementation_adoption="later")
    assert replay.disposition is (WorkflowBindingDisposition.CONFLICT if adoption else WorkflowBindingDisposition.CONFIRMED)
    assert path.read_bytes() == before
