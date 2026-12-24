"""Lexical family evidence for one read-only recovered-publication proof."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

from .entity_invalidation import DurableInvalidationQueue, EntityIdentity
from .managed_family import FamilyDeferred, FamilyPlan, ManagedFamilyAuthority, ManagedFamilyStore
from .managed_family_admission import FamilyRoutingPass, _family_gate, _FamilyReceipts, _matches_issue, _RoutingObservation
from .specification_repository import workflow_repository_client


class _RecoveredReceipts(_FamilyReceipts):
    """Read member state from the same verified graph as its relationships."""

    def __init__(self, store: ManagedFamilyStore, plan: FamilyPlan, phase: _RecoveredFamilyPhase) -> None:
        super().__init__(store.work, plan)
        self.phase = phase
        self.store = store

    def _native_open(self, github, number: int, native_id: int) -> bool:
        observation = self.phase.verify(github, self.store, self.plan)
        if number != self.phase.issue:
            raise FamilyDeferred("Recovered publication member changed")
        for member in observation.issues:
            if member.number == number and member.native_id == native_id:
                return member.state == "open"
        raise FamilyDeferred("Recovered publication member unavailable")


class _RecoveredFamilyPhase(FamilyRoutingPass):
    """Reuse a verified topology, then require a fresh closing native scan.

    The ordinary routing pass remains unable to authorize effects. This private
    specialization lives only inside one synchronous provenance invocation;
    neither a later ingress nor an effect boundary can inherit its observation.
    """

    def __init__(self, github, repository: str, issue: int) -> None:
        self.github = github
        self.repository = repository
        self.issue = issue
        self.journal = DurableInvalidationQueue(Path(os.environ.get("AUTO_CODER_INVALIDATION_DB", "~/.auto-coder/entity-invalidations.sqlite3")).expanduser())
        super().__init__(lambda repo, number: sum(self.journal.issue_change_revision(EntityIdentity(name, "issue", number)) for name in {repo, repo.casefold()}))
        self.plan: FamilyPlan | None = None
        self.observation: _RoutingObservation | None = None
        self.authorities: tuple[str, ...] = ()
        self.read_generation: int | None = None
        self.work_path: Path | None = None
        self.failed = False
        self.confirmed = False

    def _receipts(self, store: ManagedFamilyStore, plan: FamilyPlan) -> _FamilyReceipts:
        return _RecoveredReceipts(store, plan, self)

    def _identity(self, plan: FamilyPlan) -> tuple[tuple[str, ...], int]:
        p, s = plan.pair.implementation, plan.pair.specification
        keys = tuple(workflow_repository_client(self.github, repo).authority_key_for(repo, required_permissions=permissions) for repo, permissions in ((p.canonical_name, {"issues": "read"}), (p.canonical_name, {"contents": "read"}), (s.canonical_name, {"contents": "read"})))
        if any(not isinstance(key, str) or not key for key in keys):
            raise FamilyDeferred("Recovered publication family authority is ambiguous")
        with self.github._issue_read_lock:
            generation = self.github._issue_read_generation.get(p.canonical_name, 0)
        if type(generation) is not int:
            raise FamilyDeferred("Recovered publication native-read generation is unavailable")
        return keys, generation

    def _current(self, store: ManagedFamilyStore, plan: FamilyPlan) -> None:
        store.require_current(plan)
        if not self.current:
            raise FamilyDeferred("Recovered publication family validation deadline expired")
        if self.observation is None or self.failed or self.plan != plan or self.work_path != store.work.path or self._identity(plan) != (self.authorities, self.read_generation) or self._fence(plan) != self.observation.fence:
            raise FamilyDeferred("Recovered publication family validation invalidated")
        # Authority resolution and journal reads can themselves consume the
        # remaining window, including on the last check before admission.
        if not self.current:
            raise FamilyDeferred("Recovered publication family validation deadline expired")

    def verify(self, github, store: ManagedFamilyStore, plan: FamilyPlan):
        if self.failed or github is not self.github:
            raise FamilyDeferred("Recovered publication family reader changed")
        if self.observation is not None:
            self._current(store, plan)
            return self.observation
        before = self._identity(plan)
        observation = super().verify(github, store, plan)
        if observation.fence is None or self._identity(plan) != before:
            raise FamilyDeferred("Recovered publication family authority changed during observation")
        self.plan, self.observation = plan, observation
        self.authorities, self.read_generation = before
        self.work_path = store.work.path
        # Only this synchronous proof may reuse topology. The mandatory closing
        # scan must also finish inside this fixed interval; no wait or subsequent
        # ingress/effect validation can renew or inherit it. Ordinary routing's
        # separate five-second window is unchanged.
        self._expires = self._clock() + 30.0
        return observation

    def confirm(self) -> None:
        if self.observation is not None and self.plan is not None:
            store = ManagedFamilyStore()
            self._current(store, self.plan)
            ManagedFamilyAuthority(self.github, store=store).verify(self.plan, before_publication=self.observation.issues)
            # The target may change while the remaining siblings are read.
            latest = self.github.get_issue_dispatch_snapshot_strict(self.repository, self.issue, fresh=True)
            if not _matches_issue(self.observation.issues, self.repository, self.issue, latest):
                raise FamilyDeferred("Recovered publication target revision changed during closing validation")
            gate = _family_gate(self.github, self.repository, self.issue, work=store.work, routing_pass=self, for_start=False)
            if gate is None or not gate.eligible:
                raise FamilyDeferred(gate.reason if gate is not None else "Recovered publication family disappeared")
            self._current(store, self.plan)
            self.confirmed = True

    def invalidate(self, plan: FamilyPlan | None = None) -> None:
        self.failed = True
        super().invalidate(plan)


_phase: ContextVar[_RecoveredFamilyPhase | None] = ContextVar("recovered_publication_family_phase", default=None)


@contextmanager
def recovered_publication_family_phase(github, repository: str, issue: int) -> Iterator[_RecoveredFamilyPhase | None]:
    """Create evidence internally; callers cannot supply a snapshot or verdict."""
    capable = callable(getattr(github, "authority_key_for", None)) and hasattr(github, "_issue_read_lock") and hasattr(github, "_issue_read_generation")
    if not capable:
        # Lightweight ports retain every original independent native check.
        yield None
        return
    phase = _RecoveredFamilyPhase(github, repository, issue)
    token = _phase.set(phase)
    try:
        yield phase
        # The final native PR read can block or invalidate the reader after
        # the closing graph scan. Never renew the proof at this boundary.
        if phase.plan is not None:
            if not phase.confirmed:
                raise FamilyDeferred("Recovered publication closing validation unavailable")
            phase._current(ManagedFamilyStore(), phase.plan)
    finally:
        phase.invalidate()
        _phase.reset(token)
        phase.journal._connection.close()


def recovered_family_gate(github, repository: str, issue: int, *, work):
    phase = _phase.get()
    if phase is not None and phase.github is github and phase.repository == repository and phase.issue == issue:
        return _family_gate(github, repository, issue, work=work, routing_pass=phase, for_start=False)
    return _family_gate(github, repository, issue, work=work, for_start=False)
