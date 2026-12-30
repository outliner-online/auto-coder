import asyncio
import threading

import pytest

from auto_coder.automation_config import AutomationConfig, Candidate
from auto_coder.automation_engine import AutomationEngine
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.planning_pr_observer import PlanningPrObservationStore, PlanningPrRoleHandoffStore
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair, SpecificationPairStore
from auto_coder.workflow_pr_binding import WorkflowPrBinding, WorkflowPrBindingRepository, WorkflowPrPurpose


def binding(binding_id: str = "spec-17", *, purpose: str = "specification", pr_number: int = 17) -> WorkflowPrBinding:
    return WorkflowPrBinding(
        binding_id=binding_id,
        repository="owner/spec",
        target_branch="planning",
        head_repository="owner/spec",
        head_ref=f"work-{binding_id}",
        purpose=purpose,
        members=(3048,),
        publication_attempt="attempt-0",
        state="confirmed",
        pr_number=pr_number,
        successor_of=None,
        revision=2,
        implementation_repository="owner/app",
        specification_repository="owner/spec",
        specification_branch="planning",
    )


class Github:
    def __init__(self) -> None:
        self.head = "a" * 40
        self.state = "open"
        self.merged = False
        self.fail = False
        self.fail_numbers: set[int] = set()
        self.head_refs = {17: "work-spec-17"}
        self.change_head_during_reviews = False
        self.reads: list[tuple[str, int]] = []

    def get_pull_request_metadata_strict(self, repository, number):
        self.reads.append((repository, number))
        if self.fail or number in self.fail_numbers:
            raise RuntimeError("transport unavailable")
        return {
            "number": number,
            "state": self.state,
            "merged": self.merged,
            "head": {"sha": self.head, "ref": self.head_refs.get(number, f"work-spec-{number}"), "repo": {"full_name": repository}},
            "base": {"ref": "planning", "repo": {"full_name": repository}},
        }

    def get_pr_reviews_strict(self, repository, number, *, require_complete=False):
        assert require_complete is True
        if self.change_head_during_reviews:
            self.head = "b" * 40
            self.change_head_during_reviews = False
        return [{"id": 7, "state": "APPROVED", "commit_id": self.head}]

    def get_pr_comments_strict(self, repository, number):
        return []

    def get_check_runs_for_ref_strict(self, repository, head_sha):
        return [{"id": 91, "head_sha": head_sha, "status": "completed", "conclusion": "success"}]


def observation_path(monkeypatch, tmp_path):
    path = tmp_path / "pending.json"
    monkeypatch.setattr(
        "auto_coder.automation_engine.PlanningPrObservationStore",
        lambda repository: PlanningPrObservationStore(repository, path),
    )
    return path


def role_handoff_path(monkeypatch, tmp_path):
    path = tmp_path / "role-handoffs.json"
    monkeypatch.setattr(
        "auto_coder.automation_engine.PlanningPrRoleHandoffStore",
        lambda repository: PlanningPrRoleHandoffStore(repository, path),
    )
    return path


def test_registered_planning_pr_is_refreshed_and_delivered_by_full_identity(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    observed = []
    engine.planning_pr_observation_consumer = lambda snapshot: observed.append(snapshot) or False
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    path = observation_path(monkeypatch, tmp_path)
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert github.reads == [("owner/spec", 17), ("owner/spec", 17)]
    assert [(item.repository, item.pr_number, item.implementation_repository, item.role) for item in observed] == [("owner/spec", 17, "owner/app", "specification")]
    assert (observed[0].base_repository, observed[0].base_branch, observed[0].checks[0]["id"]) == ("owner/spec", "planning", 91)
    assert len(PlanningPrObservationStore("owner/app", path).pending()) == 1


def test_unavailable_refresh_keeps_prior_snapshot_and_restart_observes_current_head(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    engine.planning_pr_observation_consumer = lambda snapshot: False
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    path = observation_path(monkeypatch, tmp_path)
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    first = PlanningPrObservationStore("owner/app", path).pending()[0]
    github.fail = True
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert PlanningPrObservationStore("owner/app", path).pending() == (first,)
    github.fail = False
    github.head = "b" * 40
    github.state = "closed"
    github.merged = True
    restarted = AutomationEngine(github)
    restarted.planning_pr_observation_consumer = lambda snapshot: False
    monkeypatch.setattr(restarted, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    asyncio.run(restarted._reconcile_registered_planning_prs("owner/app"))
    current = PlanningPrObservationStore("owner/app", path).pending()[0]
    assert (current.head_sha, current.state, current.merged) == ("b" * 40, "closed", True)
    assert current.revision != first.revision


def test_failed_current_refresh_keeps_durable_handoff_pending_without_offering_stale_role_work(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    observation_path(monkeypatch, tmp_path)
    handoff_path = role_handoff_path(monkeypatch, tmp_path)

    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    retained = PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")
    assert [item.head_sha for item in retained] == ["a" * 40]

    # After restart GitHub now has B, but the authoritative read is unavailable.
    # A remains durable for retry and must not be represented as current work.
    restarted = AutomationEngine(github)
    monkeypatch.setattr(restarted, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    github.head = "b" * 40
    github.fail = True
    asyncio.run(restarted._reconcile_registered_planning_prs("owner/app"))
    assert restarted.current_planning_pr_observations("owner/app", "specification") == ()
    assert [item.head_sha for item in PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")] == ["a" * 40]

    async def stale_delivery_is_not_available():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(restarted.next_planning_pr_observation("specification"), 0.05)

    asyncio.run(stale_delivery_is_not_available())

    github.fail = False

    async def refresh_and_receive_current():
        await restarted._reconcile_registered_planning_prs("owner/app")
        return await restarted.next_planning_pr_observation("specification")

    current = asyncio.run(refresh_and_receive_current())
    assert current.head_sha == "b" * 40


def test_failed_binding_enumeration_withdraws_stale_role_offer_until_current_refresh(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    observation_path(monkeypatch, tmp_path)
    handoff_path = role_handoff_path(monkeypatch, tmp_path)

    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    retained = PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")
    assert [item.head_sha for item in retained] == ["a" * 40]
    assert [item.head_sha for item in engine.current_planning_pr_observations("owner/app", "specification")] == ["a" * 40]

    # GitHub has advanced, but the durable binding ledger cannot currently be
    # enumerated. A remains pending for retry and must no longer be offered as
    # an authoritative current observation.
    github.head = "b" * 40

    def unavailable_bindings(repository):
        raise RuntimeError("binding ledger unavailable")

    monkeypatch.setattr(engine, "_registered_planning_bindings", unavailable_bindings)
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert engine.current_planning_pr_observations("owner/app", "specification") == ()
    assert [item.head_sha for item in PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")] == ["a" * 40]

    async def stale_delivery_is_not_available():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(engine.next_planning_pr_observation("specification"), 0.05)

    asyncio.run(stale_delivery_is_not_available())

    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))

    async def refresh_and_receive_current():
        await engine._reconcile_registered_planning_prs("owner/app")
        return await engine.next_planning_pr_observation("specification")

    current = asyncio.run(refresh_and_receive_current())
    assert current.head_sha == "b" * 40


def test_unavailable_role_inbox_withdraws_stale_offer_until_current_handoff(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    observation_path(monkeypatch, tmp_path)
    handoff_path = role_handoff_path(monkeypatch, tmp_path)

    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert [item.head_sha for item in engine.current_planning_pr_observations("owner/app", "specification")] == ["a" * 40]

    unavailable = False
    original_read = PlanningPrRoleHandoffStore._read

    def read_or_fail(store):
        if unavailable:
            raise OSError("role inbox unavailable")
        return original_read(store)

    monkeypatch.setattr(PlanningPrRoleHandoffStore, "_read", read_or_fail)
    github.head = "b" * 40
    unavailable = True
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))

    # The failed B handoff cannot make A current. Both production accessors
    # withhold A even though it remains durable and unacknowledged.
    assert engine.current_planning_pr_observations("owner/app", "specification") == ()

    async def stale_delivery_is_not_available():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(engine.next_planning_pr_observation("specification"), 0.05)

    asyncio.run(stale_delivery_is_not_available())

    unavailable = False
    assert [item.head_sha for item in PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")] == ["a" * 40]

    async def refresh_and_receive_current():
        await engine._reconcile_registered_planning_prs("owner/app")
        return await engine.next_planning_pr_observation("specification")

    current = asyncio.run(refresh_and_receive_current())
    assert current.head_sha == "b" * 40
    assert [item.head_sha for item in PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")] == ["b" * 40]


def test_withdrawn_consumed_offer_is_requeued_after_role_inbox_recovers(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    observation_path(monkeypatch, tmp_path)
    role_handoff_path(monkeypatch, tmp_path)

    async def reconcile_and_receive_initial():
        await engine._reconcile_registered_planning_prs("owner/app")
        return await engine.next_planning_pr_observation("specification")

    initial = asyncio.run(reconcile_and_receive_initial())
    assert initial.head_sha == "a" * 40
    unavailable = False
    original_read = PlanningPrRoleHandoffStore._read

    def read_or_fail(store):
        if unavailable:
            raise OSError("role inbox unavailable")
        return original_read(store)

    monkeypatch.setattr(PlanningPrRoleHandoffStore, "_read", read_or_fail)
    unavailable = True
    with pytest.raises(OSError, match="role inbox unavailable"):
        asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert engine.current_planning_pr_observations("owner/app", "specification") == ()

    async def withdrawn_delivery_is_not_available():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(engine.next_planning_pr_observation("specification"), 0.05)

    asyncio.run(withdrawn_delivery_is_not_available())

    unavailable = False

    async def refresh_and_receive_outstanding():
        await engine._reconcile_registered_planning_prs("owner/app")
        return await engine.next_planning_pr_observation("specification")

    recovered = asyncio.run(refresh_and_receive_outstanding())
    assert recovered.head_sha == "a" * 40


def test_partial_refresh_requeues_consumed_binding_without_disturbing_other_role(tmp_path, monkeypatch):
    github = Github()
    github.head_refs[18] = "work-cleanup-18"
    engine = AutomationEngine(github)
    bindings = (
        binding(),
        binding("cleanup-18", purpose="cancellation_cleanup", pr_number=18),
    )
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter(bindings))
    observation_path(monkeypatch, tmp_path)
    handoff_path = role_handoff_path(monkeypatch, tmp_path)

    async def reconcile_and_receive_initial():
        await engine._reconcile_registered_planning_prs("owner/app")
        return await engine.next_planning_pr_observation("specification")

    initial = asyncio.run(reconcile_and_receive_initial())
    assert initial.binding_id == "spec-17"

    # Only the specification binding becomes unavailable. Its consumed but
    # unacknowledged occurrence is withdrawn, while the cleanup lane remains
    # current and queued from the same authoritative reconciliation passes.
    github.fail_numbers = {17}
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert engine.current_planning_pr_observations("owner/app", "specification") == ()
    assert [item.binding_id for item in engine.current_planning_pr_observations("owner/app", "cancellation_cleanup")] == ["cleanup-18"]

    async def withdrawn_delivery_is_not_available():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(engine.next_planning_pr_observation("specification"), 0.05)

    asyncio.run(withdrawn_delivery_is_not_available())

    github.fail_numbers.clear()

    async def reconcile_and_receive_recovered():
        await engine._reconcile_registered_planning_prs("owner/app")
        return await engine.next_planning_pr_observation("specification")

    recovered = asyncio.run(reconcile_and_receive_recovered())
    durable = PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")
    assert recovered == initial == durable[0]
    assert engine.acknowledge_planning_pr_observation(recovered) is True

    async def receive_unaffected_cleanup():
        return await engine.next_planning_pr_observation("cancellation_cleanup")

    cleanup = asyncio.run(receive_unaffected_cleanup())
    assert cleanup.binding_id == "cleanup-18"


def test_acknowledgement_is_revision_fenced(tmp_path):
    from auto_coder.planning_pr_observer import PlanningPrObserver

    store = PlanningPrObservationStore("owner/app", tmp_path / "pending.json")
    github = Github()
    first = PlanningPrObserver(github, store).observe(binding())
    github.head = "b" * 40
    second = PlanningPrObserver(github, store).observe(binding())
    assert store.acknowledge(first.binding_id, first.revision, first.delivery_id) is False
    assert store.acknowledge(second.binding_id, second.revision, second.delivery_id) is True
    assert store.pending() == ()
    delivered = []
    PlanningPrObserver(github, store, lambda observation: delivered.append(observation) or True).observe(binding())
    assert delivered == []


def test_role_handoff_stale_acknowledgement_cannot_erase_newer_observation(tmp_path, monkeypatch):
    from auto_coder.planning_pr_observer import PlanningPrObserver

    path = tmp_path / "role-handoffs.json"
    producer = PlanningPrRoleHandoffStore("owner/app", path)
    consumer = PlanningPrRoleHandoffStore("owner/app", path)
    github = Github()
    first = PlanningPrObserver(github, PlanningPrObservationStore("owner/app", tmp_path / "staging.json")).observe(binding())
    assert producer.accept(first) is True

    acknowledgement_read = threading.Event()
    finish_acknowledgement = threading.Event()
    original_write = consumer._write

    def pause_stale_acknowledgement(value):
        acknowledgement_read.set()
        assert finish_acknowledgement.wait(2)
        original_write(value)

    monkeypatch.setattr(consumer, "_write", pause_stale_acknowledgement)
    acknowledgement_result = []
    acknowledgement = threading.Thread(target=lambda: acknowledgement_result.append(consumer.acknowledge(first.binding_id, first.revision, first.delivery_id)))
    acknowledgement.start()
    assert acknowledgement_read.wait(2)

    github.head = "b" * 40
    second = PlanningPrObserver(github, PlanningPrObservationStore("owner/app", tmp_path / "second-staging.json")).observe(binding())
    delivery_result = []
    delivery = threading.Thread(target=lambda: delivery_result.append(producer.accept(second)))
    delivery.start()
    assert delivery.is_alive()

    finish_acknowledgement.set()
    acknowledgement.join(2)
    delivery.join(2)
    assert acknowledgement_result == [True]
    assert delivery_result == [True]
    reopened = PlanningPrRoleHandoffStore("owner/app", path)
    assert [(item.head_sha, item.revision) for item in reopened.pending_for_role("specification")] == [("b" * 40, second.revision)]
    assert reopened.acknowledge(first.binding_id, first.revision, first.delivery_id) is False
    assert reopened.pending_for_role("specification")[0].revision == second.revision


def test_stale_acknowledgement_cannot_erase_later_occurrence_of_same_revision(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    observation_path(monkeypatch, tmp_path)
    handoff_path = role_handoff_path(monkeypatch, tmp_path)

    async def reconcile_and_receive():
        await engine._reconcile_registered_planning_prs("owner/app")
        return await engine.next_planning_pr_observation("specification")

    first_a = asyncio.run(reconcile_and_receive())
    github.head = "b" * 40
    asyncio.run(reconcile_and_receive())
    github.head = "a" * 40
    later_a = asyncio.run(reconcile_and_receive())

    assert first_a.revision == later_a.revision
    assert first_a.delivery_id != later_a.delivery_id
    assert engine.acknowledge_planning_pr_observation(first_a) is False
    pending = PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")
    assert pending == (later_a,)
    assert engine.acknowledge_planning_pr_observation(later_a) is True


def test_role_receive_skips_superseded_same_revision_occurrence(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    observation_path(monkeypatch, tmp_path)
    handoff_path = role_handoff_path(monkeypatch, tmp_path)

    # Leave all three successful offers queued. A2 has identical content to
    # A1, but is a distinct current occurrence after the intervening B.
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    github.head = "b" * 40
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    github.head = "a" * 40
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))

    durable = PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")
    assert len(durable) == 1

    async def receive_current():
        return await engine.next_planning_pr_observation("specification")

    delivered = asyncio.run(receive_current())
    assert delivered == durable[0]
    assert delivered.head_sha == "a" * 40
    assert engine.acknowledge_planning_pr_observation(delivered) is True

    async def duplicate_delivery_is_not_available():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(engine.next_planning_pr_observation("specification"), 0.05)

    asyncio.run(duplicate_delivery_is_not_available())


def test_reconciliation_return_to_acknowledged_revision_discards_newer_stale_pending(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    path = observation_path(monkeypatch, tmp_path)
    deliveries = []

    # Revision A is consumed through the production reconciliation handoff.
    engine.planning_pr_observation_consumer = lambda snapshot: deliveries.append(snapshot.head_sha) or True
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert deliveries == ["a" * 40]

    # Revision B is observed but remains pending for its role consumer.
    github.head = "b" * 40
    engine.planning_pr_observation_consumer = lambda snapshot: deliveries.append(snapshot.head_sha) or False
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    store = PlanningPrObservationStore("owner/app", path)
    assert [snapshot.head_sha for snapshot in store.pending()] == ["b" * 40]

    # GitHub authoritatively returns to A. The intervening B makes this a new
    # transition requiring reevaluation, while obsolete B must not survive.
    github.head = "a" * 40
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert deliveries == ["a" * 40, "b" * 40, "a" * 40]
    reopened = PlanningPrObservationStore("owner/app", path)
    assert [snapshot.head_sha for snapshot in reopened.pending()] == ["a" * 40]

    # Repeating current A is at-least-once redelivery of the same pending
    # handoff, not a second revision or an independently authorized role job.
    current_revision = reopened.pending()[0].revision
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert reopened.pending()[0].revision == current_revision


def test_reconciliation_rejects_mixed_head_observation_then_delivers_next_stable_head(tmp_path, monkeypatch):
    github = Github()
    github.change_head_during_reviews = True
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    path = observation_path(monkeypatch, tmp_path)
    deliveries = []
    engine.planning_pr_observation_consumer = lambda snapshot: deliveries.append(snapshot) or False

    # Metadata starts at A, while the complete review read observes the push to
    # B. The final authoritative read detects the change before persistence or
    # delivery, even though reviews and checks both returned complete results.
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert deliveries == []
    assert PlanningPrObservationStore("owner/app", path).pending() == ()

    # The normal next reconciliation cadence obtains a stable B snapshot.
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))
    assert len(deliveries) == 1
    assert deliveries[0].head_sha == "b" * 40
    assert deliveries[0].reviews[0]["commit_id"] == "b" * 40
    assert deliveries[0].checks[0]["head_sha"] == "b" * 40
    assert PlanningPrObservationStore("owner/app", path).pending() == (deliveries[0],)


def test_reconciliation_uses_retained_pair_after_operator_configuration_change(tmp_path, monkeypatch):
    monkeypatch.setattr("auto_coder.specification_repository.default_binding_db_path", lambda: tmp_path / "pairs.sqlite3")
    monkeypatch.setattr("auto_coder.workflow_pr_binding.Path.home", lambda: tmp_path)
    monkeypatch.setattr("auto_coder.planning_pr_observer.Path.home", lambda: tmp_path)

    pair = ResolvedSpecificationPair(
        ResolvedRepositoryIdentity("owner/app", 1, "main"),
        ResolvedRepositoryIdentity("owner/spec", 2, "planning"),
        "owner/spec",
    )
    SpecificationPairStore().bind(3048, "attempt-0", pair)
    original_store = WorkflowPrBindingRepository("owner/spec")
    original = original_store.reserve(
        target_branch="planning",
        head_repository="owner/spec",
        head_ref="work-spec-17",
        purpose=WorkflowPrPurpose.SPECIFICATION,
        members=(3048,),
        publication_attempt="attempt-0",
        implementation_repository="owner/app",
        specification_repository="owner/spec",
        specification_branch="planning",
    )
    assert original.binding is not None
    original_store.confirm(
        original.binding.binding_id,
        17,
        repository="owner/spec",
        target_branch="planning",
        head_repository="owner/spec",
        head_ref="work-spec-17",
    )

    # An unrelated confirmed role exists in the newly configured repository,
    # but it has no retained pair and therefore has no authority in this run.
    unrelated_store = WorkflowPrBindingRepository("owner/new-spec")
    unrelated = unrelated_store.reserve(
        target_branch="next",
        head_repository="owner/new-spec",
        head_ref="unrelated-18",
        purpose=WorkflowPrPurpose.SPECIFICATION,
        members=(999,),
        publication_attempt="unrelated-attempt",
        implementation_repository="owner/app",
        specification_repository="owner/new-spec",
        specification_branch="next",
    )
    assert unrelated.binding is not None
    unrelated_store.confirm(
        unrelated.binding.binding_id,
        18,
        repository="owner/new-spec",
        target_branch="next",
        head_repository="owner/new-spec",
        head_ref="unrelated-18",
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    config_path = tmp_path / ".auto-coder" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('[repository."owner/app".specification]\nrepository = "owner/new-spec"\ntarget_branch = "next"\n', encoding="utf-8")
    config = AutomationConfig(repo_name="owner/app")
    assert config.SPECIFICATION_REPOSITORY == "owner/new-spec"

    github = Github()
    engine = AutomationEngine(github, config)
    deliveries = []
    engine.planning_pr_observation_consumer = lambda snapshot: deliveries.append(snapshot) or False
    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))

    assert github.reads == [("owner/spec", 17), ("owner/spec", 17)]
    assert [(item.repository, item.pr_number) for item in deliveries] == [("owner/spec", 17)]


def test_planning_reconciliation_does_not_enter_candidate_or_implementation_slot_boundaries(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    observation_path(monkeypatch, tmp_path)
    role_handoff_path(monkeypatch, tmp_path)
    slots = ImplementationSlotRepository("owner/app", 1, tmp_path / "slots.json")
    engine.implementation_slots = slots

    unrelated = Candidate("issue", {"number": 91, "title": "Unrelated implementation"}, priority=1, issue_number=91)
    engine.queue.put_nowait(unrelated)
    assert engine.queue.qsize() == 1
    assert slots.active_owners() == ()
    assert slots.available_normal_slots() == 1

    asyncio.run(engine._reconcile_registered_planning_prs("owner/app"))

    # Observation never enters either ordinary implementation boundary, while
    # the pre-existing candidate and the only implementation slot remain
    # available to unrelated implementation work.
    assert engine.queue.qsize() == 1
    assert engine.queue.get_nowait() is unrelated
    assert slots.active_owners() == ()
    assert slots.available_normal_slots() == 1
    unrelated_owner = ImplementationOwner("issue", 91)
    assert slots.reserve_new(unrelated_owner) is True
    assert slots.active_owners() == (unrelated_owner,)


def test_normal_controller_durably_delivers_head_review_and_close_without_webhook_or_injected_consumer(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda repository: iter((binding(),)))
    staging_path = observation_path(monkeypatch, tmp_path)
    handoff_path = role_handoff_path(monkeypatch, tmp_path)

    # No planning webhook and no test callback are installed. The ordinary
    # reconciliation path must use its production role-specific handoff.
    assert engine.planning_pr_observation_consumer is None

    async def reconcile_and_receive():
        await engine._reconcile_registered_planning_prs("owner/app")
        assert len(engine.current_planning_pr_observations("owner/app", "specification")) == 1
        return await engine.next_planning_pr_observation("specification")

    first_delivery = asyncio.run(reconcile_and_receive())
    handoffs = PlanningPrRoleHandoffStore("owner/app", handoff_path)
    first = handoffs.pending_for_role("specification")
    assert len(first) == 1
    assert first_delivery == first[0]
    assert (first[0].repository, first[0].pr_number, first[0].head_sha, first[0].state) == ("owner/spec", 17, "a" * 40, "open")
    assert PlanningPrObservationStore("owner/app", staging_path).pending() == ()
    assert engine.acknowledge_planning_pr_observation(first_delivery) is True

    github.head = "b" * 40
    changed_delivery = asyncio.run(reconcile_and_receive())
    changed = handoffs.pending_for_role("specification")
    assert len(changed) == 1
    assert changed_delivery == changed[0]
    assert changed[0].head_sha == "b" * 40
    assert changed[0].reviews[0]["commit_id"] == "b" * 40
    assert engine.acknowledge_planning_pr_observation(changed_delivery) is True

    github.state = "closed"
    closed_delivery = asyncio.run(reconcile_and_receive())
    closed = PlanningPrRoleHandoffStore("owner/app", handoff_path).pending_for_role("specification")
    assert len(closed) == 1
    assert closed_delivery == closed[0]
    assert (closed[0].head_sha, closed[0].state) == ("b" * 40, "closed")


def test_normal_controller_routes_cleanup_observation_only_to_cleanup_role_lane(tmp_path, monkeypatch):
    github = Github()
    engine = AutomationEngine(github)
    monkeypatch.setattr(
        engine,
        "_registered_planning_bindings",
        lambda repository: iter((binding(purpose="cancellation_cleanup"),)),
    )
    observation_path(monkeypatch, tmp_path)
    role_handoff_path(monkeypatch, tmp_path)

    async def reconcile_and_receive():
        await engine._reconcile_registered_planning_prs("owner/app")
        assert engine.current_planning_pr_observations("owner/app", "specification") == ()
        assert len(engine.current_planning_pr_observations("owner/app", "cancellation_cleanup")) == 1
        return await engine.next_planning_pr_observation("cancellation_cleanup")

    delivered = asyncio.run(reconcile_and_receive())
    assert delivered.role == "cancellation_cleanup"
    assert engine.acknowledge_planning_pr_observation(delivered) is True
    assert engine.current_planning_pr_observations("owner/app", "cancellation_cleanup") == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("newer_available", [True, False])
async def test_late_full_pass_cannot_replace_or_revive_a_targeted_refresh(tmp_path, monkeypatch, newer_available):
    github = Github()
    # Replay the reported head as opaque metadata on a synthetic role only.
    github.head = "931465736c7d5a17e8281d7f64686047127fd739"
    engine = AutomationEngine(github)
    repo = "owner/app"
    target = binding()
    peer = binding("spec-18", pr_number=18)
    # The same confirmed role can be enumerated through multiple retained pairs.
    monkeypatch.setattr(engine, "_registered_planning_bindings", lambda _: iter((target, target, peer)))
    observation_path(monkeypatch, tmp_path)
    inbox = PlanningPrRoleHandoffStore(repo, role_handoff_path(monkeypatch, tmp_path))
    await engine._reconcile_registered_planning_prs(repo)
    prior, unaffected = engine.current_planning_pr_observations(repo, "specification")
    assert github.reads == [("owner/spec", 17)] * 2 + [("owner/spec", 18)] * 2
    github.reads.clear()
    native = github.get_pull_request_metadata_strict
    held, release = threading.Event(), threading.Event()

    def metadata(repository, number):
        result = native(repository, number)
        if number == 17 and len(github.reads) == 2:
            held.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(github, "get_pull_request_metadata_strict", metadata)
    full = asyncio.create_task(engine._reconcile_registered_planning_prs(repo))
    try:
        assert await asyncio.to_thread(held.wait, 3)
        if newer_available:
            github.head = "b" * 40
        else:
            github.fail_numbers.add(17)
        newer = await asyncio.wait_for(engine._reconcile_registered_planning_prs(repo, binding_id=target.binding_id), 3)
        assert not full.done()
        assert unaffected in engine.current_planning_pr_observations(repo, "specification")
        assert github.reads == [("owner/spec", 17)] * (4 if newer_available else 3)
        github.head = prior.head_sha
    finally:
        release.set()
        await full
    current = engine.current_planning_pr_observations(repo, "specification")
    if newer_available:
        assert newer.head_sha == "b" * 40 and newer.delivery_id != prior.delivery_id
        assert {o.binding_id: o for o in current} == {target.binding_id: newer, peer.binding_id: unaffected}
        assert engine.acknowledge_planning_pr_observation(prior) is False
        assert set(o.delivery_id for o in inbox.pending()) == {newer.delivery_id, unaffected.delivery_id}
    else:
        assert newer is None and current == (unaffected,)
        assert set(o.delivery_id for o in inbox.pending()) == {prior.delivery_id, unaffected.delivery_id}
