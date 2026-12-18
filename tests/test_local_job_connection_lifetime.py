"""Real filesystem WAL lifetime checks; no collection or descriptor-limit tuning."""

from __future__ import annotations

import os
import resource
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest

from auto_coder.local_job_handoff import InvocationOutcome, LocalJobState, LocalJobStore
from auto_coder.speculative_jules_lifecycle import ArtifactClassification

from . import test_issue_publication_recovery_ingress as ingress_support
from .test_local_job_handoff import _issue_offer

recovery_case = ingress_support.recovery_case
publication_ingress = ingress_support.publication_ingress


@dataclass(frozen=True)
class DescriptorSnapshot:
    total: int
    database: int
    wal: int
    shm: int

    @property
    def owned(self) -> tuple[int, int, int]:
        return self.database, self.wal, self.shm


def snapshot(path: Path) -> DescriptorSnapshot:
    """Count kernel descriptors independently of Python connection bookkeeping."""
    # Total counts are diagnostic: unrelated stores can collect naturally.
    # Assertions below use only this store's exact filesystem identities.
    targets: Counter[str] = Counter()
    for entry in Path("/proc/self/fd").iterdir():
        try:
            targets[os.readlink(entry)] += 1
        except FileNotFoundError:
            pass  # The directory enumeration descriptor has already closed.
    return DescriptorSnapshot(sum(targets.values()), targets[str(path)], targets[str(path) + "-wal"], targets[str(path) + "-shm"])


def retain_connections(monkeypatch, store: LocalJobStore) -> list[sqlite3.Connection]:
    """Keep references so incidental GC cannot conceal missing operation closes."""
    connections: list[sqlite3.Connection] = []
    connect = store._connect

    def retained_connect():
        connection = connect()
        connections.append(connection)
        return connection

    monkeypatch.setattr(store, "_connect", retained_connect)
    return connections


def assert_closed(connections: list[sqlite3.Connection]) -> None:
    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")


def test_repeated_job_effect_and_artifact_reads_close_at_operation_boundary(tmp_path, monkeypatch):
    store, guard, identity, _, offer = _issue_offer(tmp_path)
    assert store.offer_issue(offer, identity, guard) is not None
    claim = store.claim(offer.job_id)
    assert claim is not None and claim.acquired
    artifact = store.persist_result_artifact(claim, InvocationOutcome.COMPLETED, "retained result")
    assert artifact is not None
    assert store.record_result(claim, InvocationOutcome.COMPLETED, artifact.artifact_id)
    intent = store.claim_effect_intent_if_absent(claim, "publication", "exact authority")
    expected = store.get(offer.job_id)
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    # A caller-owned connection keeps real WAL/SHM files present throughout.
    with closing(store._connect()) as caller:
        assert caller.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert caller.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        connections = retain_connections(monkeypatch, store)
        # SQLite may defer one closed DB fd while the caller holds a read lock.
        # Warm that bounded shared-file behavior before measuring repetition.
        assert store.get(offer.job_id) == expected
        before = snapshot(store.path)
        try:
            for count in (6, 24, 48):
                for _ in range(count):
                    assert store.get(offer.job_id) == expected
                    assert store.get_effect(offer.job_id, claim.record.execution_incarnation, "publication") == intent.effect
                    assert store.get_effect_strict(offer.job_id, claim.record.execution_incarnation, "publication") == intent.effect
                    assert store.get_effect_strict(offer.job_id, claim.record.execution_incarnation, "absent") is None
                    assert store.get_result_artifact(artifact.artifact_id) == artifact
                after = snapshot(store.path)
                print(f"reads batch={count} limits={limits} before={before} after={after}")
                assert after.owned == before.owned
                assert_closed(connections)
            # Store operations must not close an explicit consumer's connection.
            assert caller.execute("SELECT COUNT(*) FROM local_jobs").fetchone()[0] == 1
        finally:
            for connection in connections:
                connection.close()
    reopened = LocalJobStore(store.path)
    assert reopened.get(offer.job_id) == expected
    competing = reopened.claim(offer.job_id)
    assert competing is not None and not competing.acquired
    assert not reopened.claim_effect_intent_if_absent(claim, "publication", "replacement").inserted
    assert reopened.get_effect_strict(offer.job_id, claim.record.execution_incarnation, "publication") == intent.effect


def test_previous_transaction_only_context_retains_real_wal_descriptors(tmp_path, monkeypatch):
    store = LocalJobStore(tmp_path / "negative.sqlite3")
    with closing(store._connect()):
        connections = retain_connections(monkeypatch, store)
        # Negative control: sqlite3's previous transaction-only operation scope.
        monkeypatch.setattr(store, "_operation_connection", store._connect)
        before = snapshot(store.path)
        try:
            for _ in range(6):
                assert store.get("absent") is None
            after = snapshot(store.path)
            print(f"previous context before={before} after={after}")
            assert after.database - before.database == 6
            assert after.wal - before.wal == 6
            assert after.shm == before.shm
        finally:
            for connection in connections:
                connection.close()
    assert snapshot(store.path).owned == (0, 0, 0)


def test_operation_transaction_exit_and_read_failure_close_connections(tmp_path, monkeypatch):
    store = LocalJobStore(tmp_path / "transactions.sqlite3")
    connections = retain_connections(monkeypatch, store)
    with store._operation_connection() as connection:
        connection.execute("CREATE TABLE lifetime_probe (value TEXT)")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO lifetime_probe VALUES ('committed')")
    with pytest.raises(ValueError, match="rollback"):
        with store._operation_connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO lifetime_probe VALUES ('rolled back')")
            raise ValueError("rollback")
    with closing(store._connect()) as caller:
        assert [row[0] for row in caller.execute("SELECT value FROM lifetime_probe")] == ["committed"]
    connect = store._connect

    def unreadable():
        connection = connect()
        connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_SELECT else sqlite3.SQLITE_OK)
        return connection

    monkeypatch.setattr(store, "_connect", unreadable)
    assert store.get("absent") is None
    with pytest.raises(RuntimeError, match="local job effect lookup failed"):
        store.get_effect_strict("absent", "execution", "publication")
    assert_closed(connections)


@pytest.mark.parametrize("pragma", ["journal_mode", "busy_timeout"])
def test_connection_setup_failure_closes_opened_connection(tmp_path, monkeypatch, pragma):
    connections: list[sqlite3.Connection] = []
    connect = sqlite3.connect

    class SetupFailure(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.startswith(f"PRAGMA {pragma}="):
                raise sqlite3.OperationalError("injected setup failure")
            return super().execute(sql, parameters)

    def failing_connect(*args, **kwargs):
        connection = connect(*args, **kwargs, factory=SetupFailure)
        connections.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", failing_connect)
    with pytest.raises(sqlite3.OperationalError, match="injected setup failure"):
        LocalJobStore(tmp_path / "setup.sqlite3")
    assert_closed(connections)


def test_repeated_recovered_publication_and_ordinary_readback_bound_job_descriptors(publication_ingress, monkeypatch):
    fixture = publication_ingress
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    ingress_support.recover_via_cli(fixture)
    record = fixture.store.get(fixture.case.record.job_id)
    assert record.state is LocalJobState.SETTLED
    receipt = fixture.store.get_effect_strict(record.job_id, record.execution_incarnation, "operator_recovery")
    assert receipt is not None and receipt.state == "completed"
    # The proof opens independent stores internally; retain every raw connection
    # in this window without changing their transaction or SQLite behavior.
    connections: list[sqlite3.Connection] = []
    connect = LocalJobStore._connect

    def retained_connect(self):
        connection = connect(self)
        connections.append(connection)
        return connection

    with closing(fixture.store._connect()):
        monkeypatch.setattr(LocalJobStore, "_connect", retained_connect)
        assert fixture.store.get(record.job_id) == record
        before = snapshot(fixture.store.path)
        try:
            for iteration in range(12):
                ingress_support.recover_via_cli(fixture)
                decision, pr = ingress_support.ingress(fixture)
                assert decision.allow_ordinary_processing, decision.reason
                assert decision.classification is ArtifactClassification.LEGACY
                assert pr["_verified_non_jules_pr_origin"].startswith("operator-recovery:")
                assert "_verified_codex_pr_origin" not in pr
                reopened = LocalJobStore(fixture.store.path)
                assert reopened.get(record.job_id) == record
                assert reopened.get_effect_strict(record.job_id, record.execution_incarnation, "operator_recovery") == receipt
                after = snapshot(fixture.store.path)
                print(f"recovery iteration={iteration + 1} limits={limits} before={before} after={after}")
                assert all(current <= initial for current, initial in zip(after.owned, before.owned))
                assert_closed(connections)
            assert fixture.case.counts == {"push": 0, "create": 0, "model": 0}
        finally:
            for connection in connections:
                connection.close()
