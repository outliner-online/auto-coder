"""Retain exact-head notifications from existing specification publication and observation."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from .ci_ready import ReadyTarget, ReadyUnavailable, SpecificationEvent, _advance_stream, _database, _event, _pr_revision, _source, ci_ready_enabled, invalidation_path
from .logger_config import get_logger
from .runtime_locks import LockAcquisitionTimeout, file_lock, lock_path
from .specification_repository import SpecificationPairStore, default_binding_db_path
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBinding, WorkflowPrBindingRepository

logger = get_logger(__name__)


def _enabled(binding: WorkflowPrBinding) -> bool:
    return (
        ci_ready_enabled()
        and binding.purpose == "specification"
        and binding.repository == binding.specification_repository == binding.head_repository == os.getenv("AUTO_CODER_SPEC_PR_REPOSITORY")
        and binding.target_branch == binding.specification_branch
        and binding.implementation_repository == os.getenv("AUTO_CODER_REPOSITORY")
    )


def _registered(event: SpecificationEvent, key: str) -> tuple[WorkflowPrBinding, int | None]:
    """Recheck the retained role and every Issue's immutable pair without writing or contacting GitHub."""
    result = WorkflowPrBindingRepository(event.specification_repository).get_by_pr(event.pr_number)
    role = result.binding
    if result.disposition is not WorkflowBindingDisposition.CONFIRMED or role is None or not _enabled(role) or (role.binding_id, role.implementation_repository, role.repository, role.members) != (key, event.repository, event.specification_repository, event.issues):
        raise ReadyUnavailable()
    with closing(sqlite3.connect(default_binding_db_path().as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        pairs = {SpecificationPairStore._read_connection(db, event.repository, n) for n in event.issues}
    if len(pairs) != 1:
        raise ReadyUnavailable()
    pair = pairs.pop()
    if pair is None or (pair.implementation.canonical_name, pair.specification.canonical_name, pair.specification.target_branch) != (event.repository, event.specification_repository, role.target_branch):
        raise ReadyUnavailable()
    if pair.specification.repository_id is not None and pair.specification.repository_id == pair.implementation.repository_id:
        raise ReadyUnavailable()
    return role, pair.specification.repository_id


@dataclass(frozen=True)
class Observation:
    token: str
    revision: tuple[int, int]


def fence_specification_mutation(binding: WorkflowPrBinding, expected_head: str) -> None:
    """Persist the CAS parent under the publication lock before dispatch.

    Invalidate even reads that started before this transaction. With delivery
    enabled, failure to withdraw proof must stop the write before it is sent.
    """
    if not _enabled(binding):
        return
    with _database(invalidation_path(), write=True) as db:
        db.execute(
            """INSERT INTO ci_ready_spec_states(binding, token, creating, head, mutation_parent)
               VALUES(?, '', ?, ?, ?)
               ON CONFLICT(binding) DO UPDATE SET token='', verified_ns=NULL,
                 head=COALESCE(head, excluded.head), mutation_parent=excluded.mutation_parent""",
            (binding.binding_id, binding.state == "reserved", expected_head, expected_head),
        )


def begin_specification(binding: WorkflowPrBinding, number: int, *, publication_readback: bool = False) -> Observation | None:
    """Withdraw the old proof before I/O. A late read cannot supersede a newer read."""
    if not _enabled(binding):
        return None
    try:
        with ExitStack() as locks, _database(invalidation_path(), write=True) as db:
            if not publication_readback and db.execute("SELECT 1 FROM ci_ready_spec_states WHERE binding=? AND mutation_parent IS NOT NULL", (binding.binding_id,)).fetchone():
                # Only a read started after the publisher left its critical
                # section can reconcile a lost reply. Never wait on a writer
                # while holding SQLite or block ordinary planning observations.
                ledger = WorkflowPrBindingRepository(binding.repository)
                lock = lock_path(binding.repository, ledger.path, "specification-publication", binding.binding_id)
                try:
                    locks.enter_context(file_lock(lock, timeout=0, reentrant=False))
                except LockAcquisitionTimeout:
                    return None
            token = uuid4().hex
            db.execute(
                """INSERT INTO ci_ready_spec_states(binding, token, creating) VALUES(?,?,?)
                   ON CONFLICT(binding) DO UPDATE SET token=excluded.token, verified_ns=NULL""",
                (binding.binding_id, token, binding.state == "reserved"),
            )
            return Observation(token, _pr_revision(db, binding.repository, number))
    except ReadyUnavailable:
        logger.warning("Specification notification fence unavailable")
        return None


def confirm_specification(observation: Observation | None, binding: WorkflowPrBinding, native: dict) -> None:
    """Called only after successful native readback. Failure never retries a GitHub effect."""
    if observation is None or binding.pr_number is None:
        return
    try:
        number = binding.pr_number
        target = ReadyTarget.from_pr(binding.repository, number, native)
        if target is None or target.head_sha == "0" * 40 or target.branch != binding.target_branch or native["head"]["ref"] != binding.head_ref or native["head"]["repo"]["full_name"] != binding.repository:
            return
        product, key = binding.implementation_repository, binding.binding_id
        with _database(invalidation_path(), write=True) as db:
            state = db.execute("SELECT * FROM ci_ready_spec_states WHERE binding=? AND token=?", (key, observation.token)).fetchone()
            if not state or observation.revision != _pr_revision(db, binding.repository, number):
                return
            # The parent alone cannot disprove a still-pending remote CAS.
            if state["mutation_parent"] == target.head_sha:
                return
            kind = "spec_pr.created" if state["creating"] else "spec_pr.updated"
            timestamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            sequence = state["sequence"]
            event = SpecificationEvent(_source(db, product, None).watermark + 1, "evt_" + uuid4().hex, timestamp, product, number, target.head_sha, kind, binding.repository, binding.members)
            role, repository_id = _registered(event, key)
            if role != binding or (repository_id is not None and any(native[side]["repo"].get("id") != repository_id for side in ("head", "base"))):
                return
            # A pre-existing registration observed for the first time is a
            # baseline, never a retrospective creation. Preserve A -> B -> A.
            if state["creating"] or (state["head"] is not None and state["head"] != target.head_sha):
                sequence = event.sequence
                db.execute("INSERT INTO ci_ready_spec_events VALUES(?,?,?,?,?,?,?,?,?,?)", (product, sequence, event.event_id, timestamp, number, target.head_sha, kind, binding.repository, json.dumps(binding.members), key))
                _advance_stream(db, product, sequence)
            db.execute("UPDATE ci_ready_spec_states SET token='', head=?, sequence=?, verified_ns=?, receipt_count=?, position=?, creating=0, mutation_parent=NULL WHERE binding=?", (target.head_sha, sequence, time.time_ns(), *observation.revision, key))
    except (ReadyUnavailable, KeyError, TypeError, ValueError):
        logger.warning("Specification notification confirmation unavailable")


def current_specification(db: sqlite3.Connection, event: SpecificationEvent, opened_ns: int) -> bool:
    known = db.execute("SELECT * FROM ci_ready_spec_events WHERE repository=? AND sequence=?", (event.repository, event.sequence)).fetchone()
    if not known or _event(known) != event:
        raise ReadyUnavailable()
    state = db.execute("SELECT * FROM ci_ready_spec_states WHERE binding=?", (known["binding"],)).fetchone()
    if not state or state["mutation_parent"] is not None or state["sequence"] != event.sequence or state["head"] != event.head_sha:
        return False
    # Require a new strict read after restart or a missed maintenance cycle.
    now = time.time_ns()
    verified = state["verified_ns"]
    if not verified or verified < opened_ns or not 0 <= now - verified <= 120_000_000_000:
        return False
    _registered(event, known["binding"])
    return _pr_revision(db, event.specification_repository, event.pr_number) == (state["receipt_count"], state["position"])
